# SPDX-License-Identifier: Apache-2.0

from typing import TYPE_CHECKING, Any, Optional, Union
import asyncio
import socket

import msgspec
import zmq

from lmcache.logging import init_logger
from lmcache.v1.memory_management import MemoryObj
from lmcache.v1.rpc_utils import get_zmq_context, get_zmq_socket
from lmcache.v1.transfer_channel.py_socket_channel import PySocketChannel, PySocketMsg
from lmcache.v1.transfer_channel.transfer_utils import (
    InitSideMsgBase,
    InitSideRetMsgBase,
    SideMsg,
)

logger = init_logger(__name__)

class MooncakeMsgBase(msgspec.Struct, tag=True):
    """Base class for all mooncake-related messages"""
    pass

class MooncakeInitRequest(MooncakeMsgBase):
    pass

class MooncakeInitResponse(MooncakeMsgBase):
    remote_hostname: str
    remote_rpc_port: int
    remote_buf_ptr: int

MooncakeMsg = Union[MooncakeInitRequest, MooncakeInitResponse]

class MooncakeChannel(PySocketChannel):
    """
    Transfer channel implementation using Mooncake TransferEngine.
    It provides one-sided TCP/RDMA writing directly to the pre-allocated remote buffer.
    """
    def __init__(
        self,
        async_mode: bool = False,
        **kwargs,
    ):
        assert "role" in kwargs
        assert "buffer_ptr" in kwargs
        assert "buffer_size" in kwargs
        assert "align_bytes" in kwargs

        # Role and Buffer Info
        self.role = kwargs["role"]
        self.buffer_ptr = kwargs["buffer_ptr"]
        self.buffer_size = kwargs["buffer_size"]
        self.page_size = kwargs["align_bytes"]

        # Backend protocol (default tcp)
        backends = kwargs.get("backends", [])
        self.protocol = "tcp"
        if backends and isinstance(backends, list) and len(backends) > 0:
            self.protocol = str(backends[0]).lower()

        # Get Mooncake TransferEngine
        try:
            from mooncake.engine import TransferEngine
        except ImportError as err:
            raise RuntimeError("Mooncake TransferEngine is not available. Please install mooncake-transfer-engine.") from err
        
        self.engine = TransferEngine()
        # 优先使用显式配置的 IP，避免容器内 hostname 解析为 loopback
        self.local_hostname = kwargs.get("mooncake_local_ip", None)
        if self.local_hostname is None:
            self.local_hostname = socket.gethostbyname(socket.gethostname())
            if self.local_hostname.startswith("127."):
                logger.warning(
                    "Mooncake local_hostname resolved to loopback %s. "
                    "Set extra_config.mooncake_local_ip in LMCache config to override.",
                    self.local_hostname,
                )
        
        logger.info(f"Initializing Mooncake TransferEngine on {self.local_hostname} with protocol {self.protocol}")
        ret = self.engine.initialize(self.local_hostname, "P2PHANDSHAKE", self.protocol, "")
        if ret != 0:
            raise RuntimeError(f"Mooncake Transfer Engine initialization failed with {ret}")
        
        self.rpc_port = self.engine.get_rpc_port()
        
        # Register the memory buffer directly
        logger.info(f"Mooncake registering buffer: ptr=0x{self.buffer_ptr:x}, size={self.buffer_size}")
        ret = self.engine.batch_register_memory([self.buffer_ptr], [self.buffer_size])
        if ret != 0:
            logger.warning(f"Failed to register memory directly to Mooncake (ret={ret})")
            
        self.remote_infos: dict[str, tuple[str, int]] = {}

        super().__init__(async_mode=async_mode, **kwargs)

    def _init_loop(self):
        """Synchronous initialization loop for handling incoming connections"""
        import zmq
        from lmcache.v1.transfer_channel.py_socket_channel import PySocketInitResponse
        
        while self.running:
            msg_received = False
            try:
                req_bytes = self.side_channel.recv()
                msg_received = True
                
                req = msgspec.msgpack.decode(
                    req_bytes, type=Union[PySocketMsg, SideMsg, MooncakeMsg]
                )
                resp = self._handle_init_msg(req)
                self.side_channel.send(msgspec.msgpack.encode(resp))
            except Exception as e:
                logger.error("Failed to process initialization loop: %s", str(e))
                # Robust FSM recovery: if we successfully recv'd but failed processing, 
                # we MUST send a dummy response to reset the ZMQ REP state machine back to "WAITING FOR RECV".
                if msg_received:
                    try:
                        error_resp = PySocketInitResponse(status="ERROR")
                        self.side_channel.send(msgspec.msgpack.encode(error_resp), flags=zmq.NOBLOCK)
                    except Exception:
                        pass
                        
                if self.running:
                    time.sleep(0.01)

    async def _async_init_loop(self):
        """Asynchronous initialization loop for handling incoming connections"""
        import zmq
        from lmcache.v1.transfer_channel.py_socket_channel import PySocketInitResponse
        
        while self.running:
            msg_received = False
            try:
                req_bytes = await self.side_channel.recv()
                msg_received = True
                
                req = msgspec.msgpack.decode(
                    req_bytes, type=Union[PySocketMsg, SideMsg, MooncakeMsg]
                )
                resp = self._handle_init_msg(req)
                await self.side_channel.send(msgspec.msgpack.encode(resp))
            except Exception as e:
                logger.error("Failed to process initialization loop: %s", str(e))
                # Robust FSM recovery for async
                if msg_received:
                    try:
                        error_resp = PySocketInitResponse(status="ERROR")
                        await self.side_channel.send(msgspec.msgpack.encode(error_resp), flags=zmq.NOBLOCK)
                    except Exception:
                        pass
                        
                if self.running:
                    await asyncio.sleep(0.01)

    def _handle_init_msg(
        self, req: Union[MooncakeMsg, InitSideMsgBase]
    ) -> Union[MooncakeMsg, InitSideRetMsgBase]:
        """Override to handle Mooncake handshake messages"""
        if isinstance(req, MooncakeInitRequest):
            resp = MooncakeInitResponse(
                remote_hostname=self.local_hostname,
                remote_rpc_port=self.rpc_port,
                remote_buf_ptr=self.buffer_ptr,
            )
            logger.info("Replying Mooncake initialization response")
            return resp
        elif isinstance(req, InitSideMsgBase):
            return self.handle_init_side_msg(req)
        else:
            raise ValueError(f"Unsupported message type: {type(req)}")

    def lazy_init_peer_connection(
        self,
        local_id: str,
        peer_id: str,
        peer_init_url: str,
        init_side_msg: Optional[InitSideMsgBase] = None,
    ) -> Optional[InitSideRetMsgBase]:
        """Establish connection with remote Mooncake peer to exchange pointers and rpc port"""
        init_tmp_socket = get_zmq_socket(
            self.zmq_context,
            peer_init_url,
            "tcp",
            zmq.REQ,
            "connect",
        )

        req = MooncakeInitRequest()
        init_tmp_socket.send(msgspec.msgpack.encode(req))

        resp_bytes = init_tmp_socket.recv()
        resp = msgspec.msgpack.decode(resp_bytes, type=MooncakeMsg)
        
        if not isinstance(resp, MooncakeInitResponse):
            raise ValueError(f"Expected MooncakeInitResponse, got {type(resp)}")

        remote_session = f"{resp.remote_hostname}:{resp.remote_rpc_port}"
        self.remote_infos[peer_id] = (remote_session, resp.remote_buf_ptr)
        
        logger.info(f"Mooncake registered remote peer {peer_id}: session={remote_session}, remote_buf_ptr=0x{resp.remote_buf_ptr:x}")

        init_ret_msg: Optional[InitSideRetMsgBase] = None
        if init_side_msg is not None:
            init_ret_msg = self.send_init_side_msg(
                init_tmp_socket,
                init_side_msg,
            )

        init_tmp_socket.close()
        return init_ret_msg

    def remote_xfer_handler_exists(self, receiver_or_sender_id: str) -> bool:
        return receiver_or_sender_id in self.remote_infos

    def get_local_mem_indices(
        self, objects: Union[list[bytes], list[MemoryObj]]
    ) -> list[int]:
        local_indices = []
        if isinstance(objects[0], MemoryObj):
            for mem_obj in objects:
                assert isinstance(mem_obj, MemoryObj)
                local_indices.append(mem_obj.meta.address)
        else:
            raise NotImplementedError("Sending raw bytes is not supported in MooncakeChannel")
        return local_indices

    def batched_write(
        self,
        objects: Union[list[bytes], list[MemoryObj]],
        transfer_spec: Optional[dict] = None,
    ) -> int:
        assert transfer_spec is not None
        
        receiver_id = transfer_spec["receiver_id"]
        remote_indexes = transfer_spec["remote_indexes"]
        
        remote_session, remote_base_ptr = self.remote_infos[receiver_id]
        
        local_indices = self.get_local_mem_indices(objects)
        
        local_ptrs = []
        remote_ptrs = []
        sizes = []
        
        logger.info(f"[MooncakeChannel] Sending {len(remote_indexes)} chunks to {remote_session} via direct write")
        
        for local_idx, remote_idx in zip(local_indices, remote_indexes, strict=True):
            local_ptr = self.buffer_ptr + local_idx * self.page_size
            remote_ptr = remote_base_ptr + remote_idx * self.page_size
            
            local_ptrs.append(local_ptr)
            remote_ptrs.append(remote_ptr)
            sizes.append(self.page_size)
            
        ret = self.engine.batch_transfer_sync_write(
            remote_session,
            local_ptrs,
            remote_ptrs,
            sizes,
        )
        
        if ret != 0:
            raise RuntimeError(f"Failed to perform Mooncake batched_write, ret={ret}")
        # 写入成功日志
        logger.info(f"[MooncakeChannel] Write completed: {len(objects)} chunks to {remote_session}")
        
        return len(objects)

    def batched_read(
        self,
        buffers: Union[list[bytes], list[MemoryObj]],
        transfer_spec: Optional[dict] = None,
    ) -> int:
        raise NotImplementedError("batched_read is not supported or needed for one-sided write Mooncake PD backend")

    def batched_send(self, objects, transfer_spec=None) -> int:
        raise NotImplementedError

    def batched_recv(self, buffers, transfer_spec=None) -> int:
        raise NotImplementedError

    async def async_batched_write(self, objects, transfer_spec=None) -> int:
        return self.batched_write(objects, transfer_spec)

    async def async_batched_read(self, buffers, transfer_spec=None) -> int:
        raise NotImplementedError

    async def async_batched_send(self, objects, transfer_spec=None) -> int:
        raise NotImplementedError

    async def async_batched_recv(self, buffers, transfer_spec=None) -> int:
        raise NotImplementedError

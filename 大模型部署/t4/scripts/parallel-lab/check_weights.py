import json, struct, sys
from pathlib import Path
from collections import Counter
p=Path(sys.argv[1]).resolve()
c=json.loads((p/'config.json').read_text())
q=c.get('quantization_config') or c.get('text_config',{}).get('quantization_config')
assert 'Qwen3_5ForConditionalGeneration' in c.get('architectures',[]), '架构与本手册不同，停止核对'
assert q and q.get('quant_method')=='fp8', f'量化格式不是本手册验证目标fp8：{q}'
index=json.loads((p/'model.safetensors.index.json').read_text())['weight_map']
assert index, '空索引'
headers={}; dtypes=Counter(); total=0
for shard in sorted(set(index.values())):
    f=(p/shard).resolve()
    assert f.is_relative_to(p), f'非法分片路径：{shard}'
    size=f.stat().st_size
    with f.open('rb') as stream:
        length=struct.unpack('<Q',stream.read(8))[0]
        assert 0<length<=100*1024**2 and 8+length<=size
        h=json.loads(stream.read(length))
    for name,value in h.items():
        if name=='__metadata__': continue
        begin,end=value['data_offsets']
        assert 0<=begin<=end<=size-8-length, f'分片截断：{name}'
        dtypes[value['dtype']]+=1
    headers[shard]=h;total+=size
for tensor,shard in index.items(): assert tensor in headers[shard], f'索引tensor缺失：{tensor}'
assert any(k.startswith('F8') for k in dtypes), f'未发现FP8权重：{dtypes}'
print('quantization_config:',q)
print('分片数量:',len(headers),'权重文件GiB:',round(total/1024**3,3),'dtype统计:',dict(dtypes))
print('结构检查通过；不代替下载源完整内容校验，也不证明Marlin已执行。')

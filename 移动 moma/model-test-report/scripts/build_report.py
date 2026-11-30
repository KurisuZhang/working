#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模型测试报告生成器 (单文件 HTML, 零第三方依赖, 双击可开)
================================================================
由《模型上线测试工程》的 build_html_report.py 抽取标准化而来, 供供应商/第三方
在完成测试后, 将测试结果 JSON 一键转成可读、可分享、可离线打开的单文件 HTML 报告。

数据源(兼容两种)：
  1) 测试结果「目录」: 目录下含若干 *_results.json (pytest 会话格式,
     每个文件形如 {"endpoint":..,"model":..,"model_scope":..,"results":[...],"pending":[...]})
  2) 单个(或多个)结果 JSON 文件: 可指向
     - 会话格式(含顶层 "results" 数组)
     - 平铺用例数组(本身就是 case 数组)
     - 含 "cases" 键的对象

用例字段(每条 case):
  no / name / cat / pri / ok(True=通过 False=失败 None=跳过)
  detail(断言判断/失败原因) / dur_ms / http[](HTTP交互: method/url/status/
  req_headers/req_body/resp_headers/resp_body/note/time) / extra(附加数据)

用法:
  python build_report.py --results <目录或json或逗号分隔列表> [--out out.html] [--title 标题]
  python build_report.py -r results/pytest_20261027_135000 -o report.html --title "GLM-5.3 上线测试报告"

退出码: 0=成功 1=参数/数据错误
"""
import argparse
import glob
import json
import os
import sys
import time

# ---------------------------------------------------------------------------
# 模块分组规则(与用例编号前缀对应, 可用 --group 覆盖)
# ---------------------------------------------------------------------------
DEFAULT_GROUP_RULES = [
    ("MM-", "multimodal", "多模态测试"),
    ("SEC-", "security", "安全测试"),
    ("CP-", "compat", "兼容性测试"),
    ("S-", "stability", "稳定性测试"),
    ("P-", "perf", "性能测试"),
    ("A-", "accuracy", "精度测试"),
    ("G-", "func", "功能测试"),
    ("F-", "func", "功能测试"),
]
# 模块展示顺序
DEFAULT_MODULE_ORDER = [
    ("func", "功能测试"), ("security", "安全测试"), ("compat", "兼容性测试"),
    ("perf", "性能测试"), ("stability", "稳定性测试"), ("accuracy", "精度测试"),
    ("multimodal", "多模态测试"),
]

# 生效中的分组规则(模块级, 可在 main 中追加 --group 覆盖)
_GROUP_RULES = [list(x) for x in DEFAULT_GROUP_RULES]

# ---------------------------------------------------------------------------
# 前端: 单文件交互式报告 (总览 + 模块分类 + 用例详情)
# ---------------------------------------------------------------------------
_CSS = """
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;background:#f4f6f9;color:#1f2937;font-size:14px}
.wrap{max-width:1400px;margin:0 auto;padding:16px}
header.top{background:linear-gradient(135deg,#16324f,#1e6bb8);color:#fff;border-radius:10px;padding:22px 26px;box-shadow:0 2px 10px rgba(15,23,42,.18)}
header.top h1{font-size:20px;font-weight:600;display:flex;align-items:center;gap:10px}
header.top h1 .sub{font-size:12px;font-weight:400;opacity:.75}
.meta-chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.chip{background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.22);border-radius:6px;padding:4px 10px;font-size:12px}
.chip b{font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:16px}
.card{background:#fff;border-radius:10px;padding:16px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb}
.card .num{font-size:30px;font-weight:700}
.card .lbl{font-size:12px;color:#6b7280;margin-top:2px}
.card.total .num{color:#1e6bb8}.card.pass .num{color:#16a34a}
.card.fail .num{color:#dc2626}.card.skip .num{color:#d97706}.card.rate .num{color:#0f172a}
.modbars{background:#fff;border-radius:10px;padding:16px 18px;margin-top:14px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb}
.modbars h3,.failbox h3{font-size:14px;margin-bottom:12px;color:#0f172a}
.modrow{display:grid;grid-template-columns:150px 1fr 220px;gap:10px;align-items:center;padding:7px 0;border-bottom:1px dashed #f0f1f3}
.modrow:last-child{border-bottom:none}
.modname{font-weight:600;font-size:13px;cursor:pointer}
.modname .cnt{font-weight:400;color:#6b7280;font-size:12px;margin-left:6px}
.bar{height:10px;border-radius:5px;background:#e5e7eb;overflow:hidden;display:flex}
.bar .p{background:#22c55e}.bar .f{background:#ef4444}.bar .s{background:#f59e0b}
.modstat{font-size:12px;color:#4b5563;text-align:right}
.failbox{background:#fff;border-radius:10px;padding:16px 18px;margin-top:14px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb}
.failbox li{list-style:none;padding:6px 0;border-bottom:1px dashed #f0f1f3;font-size:13px}
.failbox li a{color:#dc2626;font-weight:600;cursor:pointer;text-decoration:none}
.failbox li span{color:#6b7280}
.main{display:grid;grid-template-columns:330px 1fr;gap:14px;margin-top:16px;align-items:start}
aside.tree{background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb;position:sticky;top:12px;max-height:calc(100vh - 24px);overflow:auto}
.tools{padding:10px 12px;border-bottom:1px solid #e5e7eb;display:flex;flex-direction:column;gap:8px}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.fbtn{border:1px solid #d1d5db;background:#f9fafb;color:#374151;border-radius:14px;padding:3px 11px;font-size:12px;cursor:pointer}
.fbtn.on{background:#1e6bb8;color:#fff;border-color:#1e6bb8}
.tools input{border:1px solid #d1d5db;border-radius:6px;padding:6px 9px;font-size:12px;outline:none}
.tools input:focus{border-color:#1e6bb8}
.mod{border-bottom:1px solid #f0f1f3}
.mod-h{padding:9px 12px;font-weight:600;font-size:13px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;user-select:none}
.mod-h:hover{background:#f8fafc}
.mod-h .mstat{font-size:11px;font-weight:400}
.mstat .p{color:#16a34a}.mstat .f{color:#dc2626}.mstat .s{color:#d97706}
.case-list{display:none}
.mod.open .case-list{display:block}
.case-item{padding:6px 12px 6px 20px;font-size:12.5px;cursor:pointer;display:flex;gap:8px;align-items:center;border-left:3px solid transparent}
.case-item:hover{background:#eff6fc;border-left-color:#93c5fd}
.case-item.sel{background:#e8f1fb;border-left-color:#1e6bb8}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.dot.pass{background:#22c55e}.dot.fail{background:#ef4444}.dot.skip{background:#f59e0b}
.case-item .no{font-weight:600;color:#374151;white-space:nowrap}
.case-item .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#4b5563}
article.detail{background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.08);border:1px solid #e5e7eb;padding:18px 22px;min-height:400px}
.case-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding-bottom:12px;border-bottom:1px solid #e5e7eb}
.case-head h2{font-size:17px}
.badge{font-size:12px;font-weight:700;border-radius:5px;padding:3px 10px;color:#fff}
.badge.pass{background:#16a34a}.badge.fail{background:#dc2626}.badge.skip{background:#d97706}
.tag{background:#eef2f7;border-radius:4px;padding:3px 8px;font-size:12px;color:#374151}
.sec{margin-top:16px}
.sec>h3{font-size:13.5px;color:#0f172a;border-left:4px solid #1e6bb8;padding-left:8px;margin-bottom:9px}
pre.assert{background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;padding:12px;font-family:Consolas,'Courier New',monospace;font-size:12.5px;white-space:pre-wrap;word-break:break-all;line-height:1.55}
.http-card{border:1px solid #e5e7eb;border-radius:9px;margin-bottom:12px;overflow:hidden}
.http-h{background:#f1f5f9;padding:9px 12px;font-size:12.5px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.http-h .m{font-weight:700;color:#1e6bb8}
.http-h .u{color:#475569;word-break:break-all;font-family:Consolas,monospace}
.st{font-weight:700;border-radius:4px;padding:1px 7px;color:#fff;font-size:12px}
.st.s2{background:#16a34a}.st.s4{background:#d97706}.st.s5{background:#dc2626}.st.s0{background:#64748b}
.http-h .nt{color:#94a3b8;font-size:11.5px}
.http-cols{display:grid;grid-template-columns:1fr 1fr;gap:0}
.hcol{padding:10px 12px}
.hcol.req{border-right:1px solid #e5e7eb;background:#fcfdff}
.hcol h4{font-size:12px;color:#64748b;margin-bottom:7px}
table.kv{width:100%;border-collapse:collapse;margin-bottom:8px}
table.kv td{border:1px solid #eef0f3;padding:3px 7px;font-size:11.5px;word-break:break-all;vertical-align:top}
table.kv td.k{width:38%;color:#475569;background:#f8fafc}
table.kv tr.rid td{background:#fefce8;font-weight:600}
pre.body{background:#0f172a;color:#e2e8f0;border-radius:7px;padding:10px;font-family:Consolas,monospace;font-size:11.5px;white-space:pre-wrap;word-break:break-all;max-height:360px;overflow:auto;line-height:1.5}
.extra-text{background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px;font-size:12.5px;color:#374151;line-height:1.6}
table.data{border-collapse:collapse;margin-top:10px;width:100%}
table.data th{background:#f1f5f9;border:1px solid #e5e7eb;padding:6px 10px;font-size:12px;text-align:left}
table.data td{border:1px solid #e5e7eb;padding:5px 10px;font-size:12px}
.empty{color:#94a3b8;padding:40px;text-align:center}
footer{color:#94a3b8;font-size:12px;text-align:center;padding:18px}
@media (max-width:900px){.main{grid-template-columns:1fr}aside.tree{position:static;max-height:340px}.http-cols{grid-template-columns:1fr}.hcol.req{border-right:none;border-bottom:1px solid #e5e7eb}}
"""

_JS = r"""
const R = window.R;
const PREFIX_MODULES = R.moduleOrder; // [[key,label],...]
const state = {filter:"all", q:"", moduleOpen:{}, cur:null};
function status(c){return c.ok===false?"fail":(c.ok===true||c.ok===1?"pass":"skip")}
function esc(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;")}
function fmtDur(ms){if(ms==null)return "-";if(ms<1000)return ms+" ms";const s=ms/1000;if(s<60)return s.toFixed(1)+" s";const m=s/60;if(m<60)return m.toFixed(1)+" min";return (m/60).toFixed(1)+" h"}
function fmtTime(t){if(!t)return "";const d=new Date(t*1000);const p=n=>(n<10?"0":"")+n;return p(d.getHours())+":"+p(d.getMinutes())+":"+p(d.getSeconds())}
function pretty(s){if(!s)return "(空)";try{const o=JSON.parse(s);return JSON.stringify(o,null,2)}catch(e){return s}}
const CASES=R.cases.map(c=>({...c,_g:c._g||"other",_s:status(c)}));
const byNo={};CASES.forEach(c=>byNo[c.no]=c);
function visible(c){const f=state.filter;if(f!=="all"&&c._s!==f)return false;if(state.q){const q=state.q.toLowerCase();if(!(c.no.toLowerCase().includes(q)||(c.name||"").toLowerCase().includes(q)||(c.detail||"").toLowerCase().includes(q)))return false}return true}
function renderOverview(){
  const n=CASES.length,p=CASES.filter(c=>c._s==="pass").length,f=CASES.filter(c=>c._s==="fail").length,s=n-p-f;
  document.getElementById("c-total").textContent=n;
  document.getElementById("c-pass").textContent=p;
  document.getElementById("c-fail").textContent=f;
  document.getElementById("c-skip").textContent=s;
  document.getElementById("c-rate").textContent=n?((p/n)*100).toFixed(1)+"%":"-";
  document.getElementById("c-dur").textContent=fmtDur(R.meta.total_ms||CASES.reduce((a,c)=>a+(c.dur_ms||0),0));
  let rowsHtml="";
  for(const[key,label]of PREFIX_MODULES){
    const cs=CASES.filter(c=>c._g===key);
    if(!cs.length)continue;
    const p=cs.filter(c=>c._s==="pass").length,f=cs.filter(c=>c._s==="fail").length,s=cs.length-p-f;
    rowsHtml+=`<div class="modrow"><div class="modname" data-mod="${key}">${label}<span class="cnt">${cs.length} 用例</span></div>`+
      `<div class="bar"><div class="p" style="width:${cs.length?p/cs.length*100:0}%"></div><div class="f" style="width:${cs.length?f/cs.length*100:0}%"></div><div class="s" style="width:${cs.length?s/cs.length*100:0}%"></div></div>`+
      `<div class="modstat"><span class="p">通过 ${p}</span> · <span class="f">失败 ${f}</span>${s?` · <span class="s">跳过 ${s}</span>`:""}</div></div>`;
  }
  document.getElementById("modbars").innerHTML=rowsHtml;
  const fails=CASES.filter(c=>c._s==="fail");
  document.getElementById("failbox").style.display=fails.length?"":"none";
  document.getElementById("faillist").innerHTML=fails.slice(0,30).map(c=>
    `<li><a data-open="${esc(c.no)}">[${esc(c.no)}] ${esc(c.name)}</a><div><span>${esc((c.detail||"").slice(0,180))}${(c.detail||"").length>180?"…":""}</span></div></li>`).join("");
}
function renderTree(){
  let html="";
  for(const[key,label]of PREFIX_MODULES){
    const cs=CASES.filter(c=>c._g===key);
    if(!cs.length)continue;
    const vis=cs.filter(visible);
    const p=cs.filter(c=>c._s==="pass").length,f=cs.filter(c=>c._s==="fail").length,s=cs.length-p-f;
    html+=`<div class="mod ${state.moduleOpen[key]!==false?"open":""}" data-mod="${key}">`+
      `<div class="mod-h" data-toggle="${key}"><span>${label}</span><span class="mstat">`+
      `<span class="p">${p}</span> / <span class="f">${f}</span>${s?` / <span class="s">${s}</span>`:""}</span></div>`+
      `<div class="case-list">`+vis.map(c=>
        `<div class="case-item ${state.cur===c.no?"sel":""}" data-open="${esc(c.no)}">`+
        `<span class="dot ${c._s}"></span><span class="no">${esc(c.no)}</span><span class="nm">${esc(c.name)}</span></div>`).join("")+
      `</div></div>`;
  }
  document.getElementById("tree-body").innerHTML=html;
}
function kvTable(h){
  const keys=Object.keys(h||{});
  if(!keys.length)return "<div style='color:#94a3b8;font-size:11.5px'>(无头部)</div>";
  return "<table class='kv'>"+keys.map(k=>{
    const rid=/request.?id|trace.?id|correlation/i.test(k);
    return `<tr${rid?" class='rid'":""}><td class='k'>${esc(k)}</td><td>${esc(h[k])}</td></tr>`;}).join("")+"</table>";
}
function httpCards(list){
  if(!list||!list.length)return "<div class='empty'>本用例无 HTTP 交互记录(如依赖 evalscope 内部请求或本地校验)</div>";
  return list.map((h,i)=>{
    const st=h.status==null?0:h.status;
    const cls=st>=200&&st<300?"s2":(st>=400&&st<500?"s4":(st>=500?"s5":"s0"));
    return `<div class="http-card"><div class="http-h">`+
      `<span style="color:#94a3b8">#${i+1}</span><span class="m">${esc(h.method||"POST")}</span>`+
      `<span class="u">${esc(h.url||"")}</span>`+
      (st?`<span class="st ${cls}">${st}</span>`:`<span class="st s0">连接异常</span>`)+
      (h.note?`<span class="nt">${esc(h.note)}</span>`:"")+
      `<span class="nt">${fmtTime(h.time)}</span></div>`+
      `<div class="http-cols">`+
      `<div class="hcol req"><h4>请求数据</h4>${kvTable(h.req_headers)}<pre class="body">${esc(pretty(h.req_body))}</pre></div>`+
      `<div class="hcol resp"><h4>响应数据</h4>${kvTable(h.resp_headers)}<pre class="body">${esc(pretty(h.resp_body))}</pre></div>`+
      `</div></div>`;}).join("");
}
function extraBlock(e){
  if(!e)return "";
  let html=`<div class="sec"><h3>附加数据 — ${esc(e.label||"")}</h3>`;
  if(e.text)html+=`<div class="extra-text">${esc(e.text)}</div>`;
  if(e.table&&e.table.rows){
    html+=`<table class="data"><tr>`+e.table.headers.map(x=>`<th>${esc(x)}</th>`).join("")+`</tr>`+
      e.table.rows.map(r=>`<tr>`+r.map(x=>`<td>${esc(x==null?"-":x)}</td>`).join("")+`</tr>`).join("")+`</table>`;
  }
  return html+"</div>";
}
function renderDetail(){
  const box=document.getElementById("detail");
  const c=state.cur?byNo[state.cur]:null;
  if(!c){box.innerHTML="<div class='empty'>← 在左侧选择用例查看详情 (请求数据 / 响应数据 / 断言判断)</div>";return}
  const s=c._s;
  const lbl={pass:"PASS 通过",fail:"FAIL 未通过",skip:"SKIP 跳过/人工"}[s];
  box.innerHTML=`<div class="case-head"><span class="badge ${s}">${lbl}</span>`+
    `<h2>${esc(c.no)} ${esc(c.name)}</h2>`+
    `<span class="tag">优先级 ${esc(c.pri||"-")}</span><span class="tag">${esc(c.cat||"")}</span>`+
    `<span class="tag">耗时 ${fmtDur(c.dur_ms)}</span></div>`+
    `<div class="sec"><h3>断言判断</h3><pre class="assert">${esc(c.detail||"(无断言明细)")}</pre></div>`+
    `<div class="sec"><h3>请求数据 / 响应数据 ${(c.http||[]).length?("(共 "+c.http.length+" 次交互)"):''}</h3>${httpCards(c.http)}</div>`+
    extraBlock(c.extra);
  if(window.scrollTo)box.scrollIntoView({behavior:"smooth",block:"nearest"});
}
function refresh(){renderTree();renderDetail()}
document.addEventListener("click",e=>{
  const t=e.target.closest("[data-toggle],[data-open],[data-mod],[data-modopen]");
  if(!t)return;
  if(t.dataset.toggle){state.moduleOpen[t.dataset.toggle]=state.moduleOpen[t.dataset.toggle]===false?true:false;renderTree()}
  else if(t.dataset.mod){const k=t.dataset.mod;state.moduleOpen[k]=true;renderTree()}
  else if(t.dataset.open){state.cur=t.dataset.open;renderTree();renderDetail()}
});
document.querySelectorAll(".fbtn").forEach(b=>b.addEventListener("click",()=>{
  document.querySelectorAll(".fbtn").forEach(x=>x.classList.remove("on"));
  b.classList.add("on");state.filter=b.dataset.f;refresh()}));
document.getElementById("q").addEventListener("input",e=>{state.q=e.target.value.trim();renderTree()});
renderOverview();refresh();
"""

_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <h1>__TITLE__ <span class="sub">单文件报告 · 请求数据 / 响应数据 / 断言判断</span></h1>
    <div class="meta-chips">__META_CHIPS__</div>
  </header>
  <div class="cards">
    <div class="card total"><div class="num" id="c-total">0</div><div class="lbl">用例总数</div></div>
    <div class="card pass"><div class="num" id="c-pass">0</div><div class="lbl">通过</div></div>
    <div class="card fail"><div class="num" id="c-fail">0</div><div class="lbl">未通过</div></div>
    <div class="card skip"><div class="num" id="c-skip">0</div><div class="lbl">跳过 / 人工</div></div>
    <div class="card rate"><div class="num" id="c-rate">-</div><div class="lbl">通过率</div></div>
    <div class="card rate"><div class="num" id="c-dur">-</div><div class="lbl">用例总耗时</div></div>
  </div>
  <div class="modbars"><h3>模块统计</h3><div id="modbars"></div></div>
  <div class="failbox" id="failbox" style="display:none"><h3>未通过用例速览</h3><ul id="faillist"></ul></div>
  <div class="main">
    <aside class="tree">
      <div class="tools">
        <div class="filters">
          <button class="fbtn on" data-f="all">全部</button>
          <button class="fbtn" data-f="pass">通过</button>
          <button class="fbtn" data-f="fail">未通过</button>
          <button class="fbtn" data-f="skip">跳过</button>
        </div>
        <input id="q" type="text" placeholder="搜索: 用例编号 / 名称 / 明细">
      </div>
      <div id="tree-body"></div>
    </aside>
    <article class="detail" id="detail"><div class="empty">← 在左侧选择用例查看详情</div></article>
  </div>
  <footer>__FOOTER__</footer>
</div>
<script>window.R = __DATA__;</script>
<script>__JS__</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 数据装载
# ---------------------------------------------------------------------------
def _status_of(ok):
    return True if ok is True or ok == 1 else (False if ok is False or ok == 0 else None)


def _sniff_module_order(results, group_rules):
    """根据实际用例编号前缀, 动态构造模块展示顺序(保持标准顺序优先, 其余按出现序追加)。"""
    order = [list(x) for x in DEFAULT_MODULE_ORDER]
    known = {k for k, _ in order}
    for r in results:
        g = _group_of(r.get("no", ""), group_rules)
        if g and g not in known:
            label = next((lab for pre, k, lab in group_rules if k == g), g)
            order.append([g, label])
            known.add(g)
    return order


def _group_of(no, group_rules):
    for prefix, key, _label in group_rules:
        if no.startswith(prefix):
            return key
    return None


def _normalize_case(r):
    return {
        "no": r.get("no", ""),
        "cat": r.get("cat", ""),
        "name": r.get("name", ""),
        "pri": r.get("pri", ""),
        "ok": _status_of(r.get("ok")),
        "detail": r.get("detail", ""),
        "dur_ms": r.get("dur_ms"),
        "http": r.get("http") or [],
        "extra": r.get("extra"),
        "_g": _group_of(r.get("no", ""), _GROUP_RULES) or "other",
    }


def _extract_cases(obj):
    """从 json 对象中取出用例列表: 兼容会话格式/平铺数组/含 cases 键。"""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        if isinstance(obj.get("results"), list):
            return obj["results"]
        if isinstance(obj.get("cases"), list):
            return obj["cases"]
        # 可能本身就是单条用例
        if obj.get("no") or obj.get("name"):
            return [obj]
    return []


def _meta_of(obj, default=None):
    m = dict(default or {})
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("endpoint", "model", "model_scope", "scope",
                     "internal_headers", "timestamp", "title", "cases_file"):
                m[k] = v
    return m


def load_results(inputs, group_rules):
    """inputs: 目录路径 / 文件路径 / 逗号分隔列表。返回 (results, pending, meta, module_order)。"""
    files = []
    for it in inputs:
        it = it.strip()
        if not it:
            continue
        if os.path.isdir(it):
            files.extend(sorted(glob.glob(os.path.join(it, "*_results.json"))))
        elif os.path.isfile(it):
            files.append(it)
        else:
            # 可能是逗号分隔内联
            for part in it.split(","):
                part = part.strip()
                if os.path.isfile(part):
                    files.append(part)
    if not files:
        # 目录下没有 *_results.json 时, 尝试目录内任意 json
        for it in inputs:
            it = it.strip()
            if os.path.isdir(it):
                files.extend(sorted(glob.glob(os.path.join(it, "*.json"))))
    files = list(dict.fromkeys(files))  # 去重保序
    if not files:
        raise RuntimeError("未找到任何结果 JSON(检查 --results 路径是否正确)")

    results, pending, meta = [], [], {}
    for f in files:
        with open(f, encoding="utf-8") as fh:
            obj = json.load(fh)
        cases = _extract_cases(obj)
        results.extend(cases)
        if isinstance(obj, dict):
            pending.extend(obj.get("pending") or [])
            if not meta:
                meta = _meta_of(obj, meta)
    if not results:
        raise RuntimeError("结果 JSON 中无用例数据")

    module_order = _sniff_module_order(results, group_rules)
    return results, pending, meta, module_order


# ---------------------------------------------------------------------------
# 构建
# ---------------------------------------------------------------------------
def build(results, pending, meta, module_order, out_path, title=None):
    meta = dict(meta or {})
    meta.setdefault("title", title or "模型测试报告")
    total_ms = sum(int(r.get("dur_ms") or 0) for r in results)
    meta["total_ms"] = total_ms

    cases = [_normalize_case(r) for r in results]
    for p in pending or []:
        cases.append({
            "no": p.get("no", ""), "cat": p.get("cat", ""), "name": p.get("name", ""),
            "pri": p.get("pri", ""), "ok": None,
            "detail": p.get("note") or "不属本套件用例(由其它脚本执行)",
            "dur_ms": None, "http": [], "extra": None,
            "_g": _group_of(p.get("no", ""), _GROUP_RULES) or "other",
        })

    data = {"meta": meta, "cases": cases, "moduleOrder": module_order}
    data_str = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    chips = [
        ("端点", meta.get("endpoint", "-")),
        ("模型", meta.get("model", "-")),
        ("模型类型", str(meta.get("scope", meta.get("model_scope", "-")))),
        ("报告时间", meta.get("timestamp", time.strftime("%Y-%m-%d %H:%M:%S"))),
        ("用例清单", meta.get("cases_file", "-")),
    ]
    chips_html = "".join('<span class="chip">%s: <b>%s</b></span>' % (k, str(v)[:120]) for k, v in chips)
    footer = "由 model-test-report Skill 生成 · 单文件可离线打开 · 生成时间 %s" % time.strftime("%Y-%m-%d %H:%M:%S")

    html = (_HTML.replace("__TITLE__", str(meta.get("title", "模型测试报告")))
            .replace("__CSS__", _CSS)
            .replace("__META_CHIPS__", chips_html)
            .replace("__DATA__", data_str)
            .replace("__JS__", _JS)
            .replace("__FOOTER__", footer))
    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="模型测试单文件 HTML 报告生成器(标准化 Skill)")
    ap.add_argument("-r", "--results", required=True,
                    help="结果来源: 目录(自动收集 *_results.json) / 单个 json / 逗号分隔多个 json")
    ap.add_argument("-o", "--out", default="", help="输出 HTML 路径; 默认 <首目录或文件同目录>/model_test_report.html")
    ap.add_argument("--title", default="", help="报告标题(默认取 meta.title 或 '模型测试报告')")
    ap.add_argument("--group", action="append", default=[], metavar="PREFIX:KEY:LABEL",
                    help="追加用例分组规则, 如 'QA-:qa:质量测试'(可多次)")
    a = ap.parse_args()

    global _GROUP_RULES
    _GROUP_RULES = [list(x) for x in DEFAULT_GROUP_RULES]
    for g in a.group:
        parts = g.split(":")
        if len(parts) == 3:
            _GROUP_RULES.append((parts[0], parts[1], parts[2]))
    try:
        results, pending, meta, module_order = load_results([a.results], _GROUP_RULES)
    except Exception as e:
        print("加载结果失败: %s" % e)
        return 1

    out_dir = a.results if os.path.isdir(a.results) else os.path.dirname(os.path.abspath(a.results))
    out = a.out or os.path.join(out_dir, "model_test_report.html")
    build(results, pending, meta, module_order, out, title=a.title or None)
    print("单 HTML 报告已生成: %s (用例 %d 条)" % (os.path.abspath(out), len(results)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

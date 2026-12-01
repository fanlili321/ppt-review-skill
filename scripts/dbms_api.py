#!/usr/bin/env python3
"""螺丝钉数据工具箱 开放接口 API v1 —— 只读取数，不需要浏览器登录，Wind 走工具箱积分池（不扣个人积分）。

正本：~/.claude/skills/dbms-toolbox/scripts/dbms_api.py。副本（内容必须相同）：live-ppt-builder、outline-builder、ppt-review 的 scripts/dbms_api.py。
改正本后运行 bash ~/.claude/skills/dbms-toolbox/scripts/sync_copies.sh 同步并比对。

凭证：环境变量 DBMS_API_TOKEN，或文件 ~/.config/dbms/token（权限 600）。
凭证由工具箱管理员（党振铭）在「API Client → 管理凭证」生成，默认有效期 90 天。
不要把凭证写进 skill、聊天、代码仓库，也不要回显。

用法：
  python3 dbms_api.py check
  python3 dbms_api.py star screw 2020-01-01 2026-11-06 --out screw.json   # 星级按区间取全（screw/hk/dividend/global/gold）
  python3 dbms_api.py get /funds/000001/nav beginDate=2026-01-01
  python3 dbms_api.py get /valuations/dingda indexCode=000688 beginDate=2026-08-01 endDate=2026-08-14
  python3 dbms_api.py get /stocks/600519.SH/kline beginDate=2026-11-01 endDate=2026-11-30 frequency=daily
  python3 dbms_api.py index-query '{"codes":["000985.CSI"],...}'          # POST /index-queries（指数行情）
  python3 dbms_api.py price 600519.SH 00148.HK ... [--indexes 市盈率(TTM),市净率(LF)] [--out x.json]
  python3 dbms_api.py price --codes-file codes.txt --out pe_pb.json        # 个股估值/行情快照，自动按 100 只分批
  python3 dbms_api.py wind stock_data get_stock_fundamentals '{"question":"贵州茅台2025年ROE"}'
  python3 dbms_api.py wind index_data get_index_kline '{"windcode":"000300.SH","begin_date":"2026-11-01","end_date":"2026-11-30","aftype":"2"}'

在别的脚本里用：
  sys.path.insert(0, os.path.expanduser('~/.claude/skills/dbms-toolbox/scripts')); import dbms_api
  dbms_api.price_indicators(codes) / dbms_api.wind_call(server, tool, args) / dbms_api.get_all(path, params)

只允许 GET 和下面三个只读 POST：/index-queries、/stocks/price-indicators、/wind/call；其他写接口一律拒绝。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = 'https://dbms.yhlsd.com/api/v1'
TOKEN_FILE = Path.home() / '.config' / 'dbms' / 'token'
READONLY_POST = ('/index-queries', '/stocks/price-indicators', '/wind/call')
WIND_SERVERS = ('stock_data', 'fund_data', 'index_data', 'bond_data',
                'financial_docs', 'economic_data', 'analytics_data')


def token() -> str:
    t = os.environ.get('DBMS_API_TOKEN', '').strip()
    if not t and TOKEN_FILE.exists():
        if TOKEN_FILE.stat().st_mode & 0o077:
            os.chmod(TOKEN_FILE, 0o600)
        t = TOKEN_FILE.read_text().strip()
    if not t:
        sys.exit('没有工具箱凭证：请用户把凭证存到 ~/.config/dbms/token（见 dbms-toolbox/SKILL.md）')
    return t


def call(method: str, path: str, params=None, body=None, retries: int = 2):
    if method != 'GET' and path not in READONLY_POST:
        sys.exit(f'拒绝：{method} {path} 不在只读白名单里')
    url = BASE + path + ('?' + urllib.parse.urlencode(params) if params else '')
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        'Authorization': 'Bearer ' + token(), 'Accept': 'application/json',
        **({'Content-Type': 'application/json'} if data else {})})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:  # noqa
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode('utf-8', 'replace')[:300]
            if e.code in (401, 403):
                sys.exit(f'凭证无效、过期或无权限（HTTP {e.code}）：{msg}\n→ 请用户找管理员重新生成凭证并替换 ~/.config/dbms/token')
            if e.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1)); continue
            sys.exit(f'HTTP {e.code}：{msg}')
        except urllib.error.URLError as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1)); continue
            sys.exit(f'网络错误：{e}')


def get_all(path: str, params: dict):
    """GET 并自动翻页，返回合并后的 data 列表（或单个对象）。"""
    params = dict(params)
    out, page = [], int(params.get('page', 1))
    while True:
        if page > 1:
            params['page'] = page
        res = call('GET', path, params)
        data, meta = res.get('data'), res.get('meta') or {}
        if not isinstance(data, list):
            return res
        out += data
        pg = meta.get('pagination') or meta
        total_pages = pg.get('totalPages') or pg.get('pages')
        if not total_pages or page >= int(total_pages):
            break
        page += 1
    return {'data': out, 'meta': {'count': len(out), 'path': path, 'params': params}}


def star_range(kind: str, begin: str, end: str) -> dict:
    """星级历史按区间取全：begin+end+limit=1000（单次上限 1000 条，按日期倒序），
    truncated 时把 end 前移到本批最早日期前一天继续取。gold 一次返回全部周度记录。
    注意：参数必须分开传（urlencode 自动用 & 连接）；2026-11-10 曾因测试时把多个参数
    拼成一个字符串传给 begin 导致服务端 500，非接口问题（服务端现已改为返回 422 校验错误）。"""
    import datetime as _dt
    out, seen, cur = [], set(), end
    for _ in range(50):
        d = call('GET', f'/star-ratings/{kind}', {'begin': begin, 'end': cur, 'limit': 1000})['data']
        items = d.get('items', [])
        if not items:
            break
        key = next(k for k in ('ratingDate', 'tradeDate', 'reportDate') if k in items[0])
        for x in items:
            if begin <= x[key] <= end and x[key] not in seen:
                seen.add(x[key]); out.append(x)
        if not d.get('truncated'):
            break
        oldest = min(x[key] for x in items)
        cur = (_dt.date.fromisoformat(oldest) - _dt.timedelta(days=1)).isoformat()
    key = next((k for k in ('ratingDate', 'tradeDate', 'reportDate') if out and k in out[0]), 'reportDate')
    out.sort(key=lambda x: x[key])
    return {'data': out, 'meta': {'count': len(out), 'kind': kind, 'begin': begin, 'end': end}}


def price_indicators(codes, indexes=None, batch: int = 100) -> dict:
    """POST /stocks/price-indicators：A股/港股/美股个股快照（默认 中文简称/最新成交价/涨跌幅/市盈率(TTM)/市净率(LF)）。
    自动去重、按 100 只分批；单只失败不阻断其余。返回 {'data': {code: values}, 'failed': [...], 'meta': {...}}。
    港股 5 位代码（00148.HK）可直接传，返回的 windCode 是 4 位（0148.HK），结果仍按传入代码作键。"""
    codes = list(dict.fromkeys(c.strip() for c in codes if c and c.strip()))
    if indexes and len(indexes) > 20:
        sys.exit('indexes 单次最多 20 个')
    got, failed = {}, []
    for i in range(0, len(codes), batch):
        body = {'codes': codes[i:i + batch]}
        if indexes:
            body['indexes'] = list(indexes)
        res = call('POST', '/stocks/price-indicators', body=body)
        d = res.get('data') or {}
        for it in d.get('items', []):
            if it.get('values'):
                got[it['code']] = it['values']
            else:
                failed.append({'code': it.get('code'), 'error': it.get('error') or it})
        for f in d.get('failed', []) or []:
            failed.append(f)
        time.sleep(0.6)
    missing = [c for c in codes if c not in got and c not in {f.get('code') for f in failed}]
    failed += [{'code': c, 'error': '未返回'} for c in missing]
    return {'data': got, 'failed': failed,
            'meta': {'requested': len(codes), 'succeeded': len(got), 'failed': len(failed),
                     'indexes': indexes or 'default', 'source': '螺丝钉数据工具箱 /stocks/price-indicators（Wind）'}}


def wind_call(server: str, tool: str, args: dict) -> dict:
    """POST /wind/call：代理 Wind MCP 任意只读工具，走工具箱积分池。
    server/tool/args 的写法查 ~/.claude/skills/wind-mcp-skill/references/<领域>.md 契约（只看契约，不运行它的 CLI）。
    返回 Wind 工具的 result（通常是 {'data': {...columns/rows...}, 'error': None}）；Wind 报错时退出并打印原因。"""
    if server not in WIND_SERVERS:
        sys.exit(f'serverType 只能是 {WIND_SERVERS}')
    res = call('POST', '/wind/call', body={'serverType': server, 'toolName': tool, 'arguments': args})
    result = (res.get('data') or {}).get('result')
    if isinstance(result, dict) and result.get('error'):
        sys.exit(f'Wind 返回错误（{server}.{tool}）：{json.dumps(result["error"], ensure_ascii=False)[:400]}')
    return result


def main():
    a = sys.argv[1:]
    if not a or a[0] not in ('check', 'get', 'index-query', 'star', 'price', 'wind'):
        sys.exit(__doc__)
    out = None
    if '--out' in a:
        i = a.index('--out'); out = a[i + 1]; a = a[:i] + a[i + 2:]
    if a[0] == 'check':
        res = call('GET', '/star-ratings/screw', {'limit': 1})
        print('凭证可用；示例返回 meta：', json.dumps(res.get('meta'), ensure_ascii=False)[:300])
        return
    if a[0] == 'star':
        res = star_range(a[1], a[2], a[3])
    elif a[0] == 'get':
        params = dict(kv.split('=', 1) for kv in a[2:])
        res = get_all(a[1], params)
    elif a[0] == 'price':
        rest, indexes, codes = a[1:], None, []
        if '--indexes' in rest:
            i = rest.index('--indexes'); indexes = [x for x in rest[i + 1].split(',') if x]; rest = rest[:i] + rest[i + 2:]
        if '--codes-file' in rest:
            i = rest.index('--codes-file')
            codes += Path(rest[i + 1]).read_text().replace(',', '\n').split()
            rest = rest[:i] + rest[i + 2:]
        codes += rest
        res = price_indicators(codes, indexes)
        print(f"请求 {res['meta']['requested']} 只，成功 {res['meta']['succeeded']}，失败 {res['meta']['failed']}", file=sys.stderr)
    elif a[0] == 'wind':
        res = wind_call(a[1], a[2], json.loads(a[3]) if len(a) > 3 else {})
    else:
        res = call('POST', '/index-queries', body=json.loads(a[1]))
    text = json.dumps(res, ensure_ascii=False, indent=1)
    if out:
        Path(out).write_text(text)
        d = res.get('data') if isinstance(res, dict) else None
        n = len(d) if isinstance(d, (list, dict)) else 1
        print(f'已保存 {out}（{n} 条）')
    else:
        print(text)


if __name__ == '__main__':
    main()

"""命令行入口：供演练与人工核对。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from .peer_client import PeerClient
from .service import ROLES, PermissionDenied, Service
from .sources import ExchangeError

DEFAULT_DB = "guarantee.sqlite3"


def _clock(value: str | None):
    if value is None:
        return lambda: datetime.now(timezone.utc)
    fixed = value

    def read():
        from .timeutil import moment

        return moment(fixed, "now")

    return read


def _dump(value) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


def _build_service(args) -> Service:
    return Service(
        args.db,
        data_dir=None if args.no_seed else args.data,
        peer=PeerClient(args.peer) if args.peer else None,
        clock=_clock(args.at),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="guarantee_service", description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--no-seed", action="store_true")
    parser.add_argument("--peer", help="外方接口地址，如 http://127.0.0.1:8412")
    parser.add_argument("--at", help="固定当前时刻（带时区）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("capacity", help="交易台可接单额度")
    c = sub.add_parser("contract", help="按合同查询")
    c.add_argument("id")
    c.add_argument("--role", choices=ROLES, default="risk")
    p = sub.add_parser("portfolio", help="组合总览")
    m = sub.add_parser("maturity", help="到期退还视图")
    m.add_argument("--before", help="只列该时刻前到期的担保")

    cl = sub.add_parser("claim", help="提交/查询索赔回执")
    cl.add_argument("notice")
    cl.add_argument("--refresh", action="store_true")

    en = sub.add_parser("endorsement", help="提交续期或换号凭证")
    en.add_argument("guarantee")

    rl = sub.add_parser("release", help="财务签准解除申请")
    rl.add_argument("id")

    qe = sub.add_parser("endorsement-query", help="查询推进后的续期回执")
    qe.add_argument("guarantee")

    ar = sub.add_parser("api", help="启动本地 JSON 接口")
    ar.add_argument("--bind", default="127.0.0.1")
    ar.add_argument("--port", type=int, default=8413)

    args = parser.parse_args(argv)
    svc = _build_service(args)

    try:
        if args.command == "capacity":
            _dump(svc.capacity())
        elif args.command == "contract":
            _dump(svc.contract_view(args.role, args.id))
        elif args.command == "portfolio":
            _dump(svc.portfolio())
        elif args.command == "maturity":
            _dump(svc.ledger().maturity_returns(before=args.before))
        elif args.command == "claim":
            if args.refresh:
                _dump(svc.refresh_claim(args.notice))
            else:
                _dump(svc.submit_claim(args.notice))
        elif args.command == "endorsement":
            _dump(svc.refresh_endorsement(args.guarantee))
        elif args.command == "endorsement-query":
            _dump(svc.query_endorsement(args.guarantee))
        elif args.command == "release":
            _dump(svc.approve_release(args.id))
        elif args.command == "api":
            serve(svc, args.bind, args.port)
        return 0
    except (ExchangeError, PermissionDenied) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


def serve(svc: Service, bind: str, port: int) -> None:
    """只读接口：按角色查看合同、接单额度与解除结论。"""
    routes = {
        "/capacity": lambda: svc.capacity_view("risk"),
        "/claims": lambda: [v.as_dict() for v in svc.ledger().claims()],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            try:
                if path.startswith("/contracts/"):
                    cid = unquote(path[len("/contracts/"):])
                    role = "risk"
                    if "role=" in self.path:
                        role = self.path.split("role=")[1].split("&")[0]
                    value = svc.contract_view(role, cid)
                elif path.startswith("/releases/"):
                    value = svc.release_view("finance", unquote(path[len("/releases/"):]))
                elif path in routes:
                    value = routes[path]()
                else:
                    self._reply(404, {"error": "没有该查询"})
                    return
                self._reply(200, value)
            except PermissionDenied as exc:
                self._reply(403, {"error": str(exc)})
            except ExchangeError as exc:
                self._reply(404, {"error": str(exc)})

        def _reply(self, status, value):
            data = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer((bind, port), Handler) as server:
        print(f"接口地址 http://{bind}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())

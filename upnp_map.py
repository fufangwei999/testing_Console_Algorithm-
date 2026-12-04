#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
upnp_map.py —— 用 UPnP/IGD 在路由器上自动做端口映射（公网访问用）

用法:
    python upnp_map.py info                 # 查网关、公网 IP、当前映射
    python upnp_map.py add 8770             # 把路由器 TCP 8770 映射到本机
    python upnp_map.py add 8770 --ip 192.168.8.39
    python upnp_map.py del 8770             # 删除映射

前提:
    * 路由器开启了 UPnP（家用路由一般默认开，运营商光猫可能关着）
    * 运营商给的是真公网 IP（不是 100.64.x.x / 10.x 这类大内网）
如果这里报 "未发现 UPnP 网关"，只能进路由器后台手工做端口转发。
"""

import argparse
import re
import socket
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from typing import List, Optional, Tuple

SSDP_ADDR = ("239.255.255.250", 1900)
SSDP_ST = [
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
]
NS = "{urn:schemas-upnp-org:device-1-0}"


def local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def ssdp_locations(timeout: float = 3.0) -> List[str]:
    locs: List[str] = []
    for st in SSDP_ST:
        msg = (
            "M-SEARCH * HTTP/1.1\r\n"
            f"HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}\r\n"
            'MAN: "ssdp:discover"\r\n'
            "MX: 2\r\n"
            f"ST: {st}\r\n\r\n"
        ).encode()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.settimeout(timeout)
                s.sendto(msg, SSDP_ADDR)
                while True:
                    try:
                        data, _ = s.recvfrom(65535)
                    except socket.timeout:
                        break
                    m = re.search(rb"LOCATION:\s*(\S+)", data, re.I)
                    if m:
                        loc = m.group(1).decode("utf-8", "replace").strip()
                        if loc not in locs:
                            locs.append(loc)
        except OSError:
            continue
    return locs


def _get(url: str, body: Optional[bytes] = None, headers: Optional[dict] = None,
         timeout: float = 4.0) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def find_service(location: str) -> Optional[Tuple[str, str, str]]:
    """返回 (服务类型, 控制URL, 网关设备名)。"""
    try:
        xml = _get(location)
        root = ET.fromstring(xml)
    except Exception:
        return None
    base = re.match(r"(https?://[^/]+)", location)
    prefix = base.group(1) if base else ""

    for dev in root.iter(f"{NS}device"):
        dev_type = (dev.findtext(f"{NS}deviceType") or "")
        if "InternetGatewayDevice" not in dev_type:
            continue
        name = dev.findtext(f"{NS}friendlyName") or "gateway"
        for svc in dev.iter(f"{NS}service"):
            st = svc.findtext(f"{NS}serviceType") or ""
            if "WANIPConnection" in st or "WANPPPConnection" in st:
                ctrl = (svc.findtext(f"{NS}controlURL") or "").strip()
                if ctrl.startswith("/"):
                    ctrl = prefix + ctrl
                elif not ctrl.startswith("http"):
                    ctrl = location.rsplit("/", 1)[0] + "/" + ctrl
                return st, ctrl, name
    return None


def soap(ctrl: str, stype: str, action: str, args: List[Tuple[str, str]]) -> str:
    body = "".join(f"<{k}>{v}</{k}>" for k, v in args)
    env = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body><u:{action} xmlns:u=\"{stype}\">{body}</u:{action}></s:Body>"
        "</s:Envelope>"
    ).encode("utf-8")
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": f'"{stype}#{action}"',
    }
    return _get(ctrl, body=env, headers=headers).decode("utf-8", "replace")


def external_ip(ctrl: str, stype: str) -> str:
    try:
        xml = soap(ctrl, stype, "GetExternalIPAddress", [])
        m = re.search(r"<NewExternalIPAddress>(.*?)</NewExternalIPAddress>", xml, re.S)
        return (m.group(1).strip() if m else "") or "未知"
    except Exception as e:
        return f"查询失败: {e}"


def add_map(ctrl: str, stype: str, port: int, ip: str, desc: str = "AI Deploy Console") -> str:
    return soap(ctrl, stype, "AddPortMapping", [
        ("NewRemoteHost", ""),
        ("NewExternalPort", str(port)),
        ("NewProtocol", "TCP"),
        ("NewInternalPort", str(port)),
        ("NewInternalClient", ip),
        ("NewEnabled", "1"),
        ("NewPortMappingDescription", desc),
        ("NewLeaseDuration", "0"),
    ])


def del_map(ctrl: str, stype: str, port: int) -> str:
    return soap(ctrl, stype, "DeletePortMapping", [
        ("NewRemoteHost", ""),
        ("NewExternalPort", str(port)),
        ("NewProtocol", "TCP"),
    ])


def main(argv: Optional[List] = None) -> int:
    p = argparse.ArgumentParser(description="UPnP 端口映射（公网访问控制台用）")
    p.add_argument("action", choices=["info", "add", "del"])
    p.add_argument("port", nargs="?", type=int, default=8770)
    p.add_argument("--ip", default="", help="内网目标 IP，默认取本机出口 IP")
    args = p.parse_args(argv)

    print("搜索 UPnP 网关 ...")
    locs = ssdp_locations()
    if not locs:
        print("✗ 未发现 UPnP 网关。可能原因：路由器关闭了 UPnP、或不在同一网段。\n"
              "  只能进路由器后台手工做端口转发：TCP %d -> %s:%d"
              % (args.port, local_ip(), args.port))
        return 1

    svc = None
    for loc in locs:
        svc = find_service(loc)
        if svc:
            break
    if not svc:
        print("✗ 找到了设备但没找到 WANIPConnection/WANPPPConnection 服务，无法自动映射")
        return 1

    stype, ctrl, name = svc
    ip = args.ip or local_ip()
    print(f"网关     : {name}")
    print(f"控制接口 : {ctrl}")
    print(f"公网 IP  : {external_ip(ctrl, stype)}")
    print(f"本机内网 : {ip}")

    if args.action == "info":
        return 0

    if args.action == "add":
        try:
            add_map(ctrl, stype, args.port, ip)
            print(f"✓ 已添加映射：TCP {args.port} -> {ip}:{args.port}")
            print(f"  公网访问地址： http://{external_ip(ctrl, stype)}:{args.port}/")
            return 0
        except Exception as e:
            print(f"✗ 添加失败：{e}")
            return 1

    try:
        del_map(ctrl, stype, args.port)
        print(f"✓ 已删除 TCP {args.port} 的映射")
        return 0
    except Exception as e:
        print(f"✗ 删除失败：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

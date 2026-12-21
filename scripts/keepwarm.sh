#!/bin/bash
# 让 Funnel 入口节点到 cua 节点的直连路线一直有流量。
# 空闲一段时间后 Tailscale 要重新找直连路线，那一瞬间进来的请求偶尔会被 claude.ai 那边报 Bad Gateway。
# 用公共 DNS 解析出入口 IP，逐个打一下不需要登录的元数据地址。
H=mcp.example.net
for ip in $(dig +short @1.1.1.1 "$H" A 2>/dev/null | sort -u); do
  curl -s -o /dev/null --max-time 10 --resolve "$H:443:$ip" "https://$H/.well-known/oauth-authorization-server" || true
done

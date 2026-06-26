#!/bin/sh
echo "========================================"
echo "  OpenCode Setup"
echo "========================================"

if ! command -v node > /dev/null 2>&1; then
    echo "ERRO: Node.js nao encontrado."
    echo "Execute 'make' com BR2_PACKAGE_NODEJS=y"
    exit 1
fi

echo "Configurando rede..."
for iface in eth0 eth1 enp0s3 enp0s8; do
    [ -d /sys/class/net/$iface ] && udhcpc -i $iface -q 2>/dev/null && break
done
IP=$(ip addr show 2>/dev/null | grep 'inet ' | awk '{print $2}' | head -1)
[ -n "$IP" ] && echo "IP: $IP" || echo "AVISO: sem IP"

if ! command -v opencode > /dev/null 2>&1; then
    echo ""
    echo "Instalando opencode..."
    npm install -g opencode-ai
    [ $? -ne 0 ] && echo "Falha na instalacao." && exit 1
fi

echo ""
echo "Iniciando opencode..."
opencode

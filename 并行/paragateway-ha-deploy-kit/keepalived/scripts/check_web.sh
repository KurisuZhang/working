#!/bin/bash
c1=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8080/api/system-settings/branding)
[ "$c1" = "200" ] || exit 1
c2=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8000/api/system-settings/branding)
[ "$c2" = "200" ] || exit 1
exit 0

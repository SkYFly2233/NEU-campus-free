#!/system/bin/sh

(
  until [ "$(getprop init.svc.bootanim)" = "stopped" ]; do
    sleep 10
  done

  if [ -f "/data/adb/box_pro/scripts/start.sh" ]; then
    chmod 755 /data/adb/box_pro/scripts/*
    /data/adb/box_pro/scripts/start.sh
  else
    echo "未找到文件 '/data/adb/box_pro/scripts/start.sh'"
  fi
)&

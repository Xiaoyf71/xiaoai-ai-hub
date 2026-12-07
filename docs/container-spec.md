migpt 容器规格（2026-12-06 由 docker inspect 现网再生）
image: migpt-next-2:local（260MB，基于 whBettering/migpt-next-2 源码构建）
cmd: node app.js（entrypoint docker-entrypoint.sh）
restart: always
env: TZ=Asia/Shanghai（业务密钥不走 env，走 secrets.json 只读挂载）
log: json-file，max-size=10m，max-file=3
mounts:
  /opt/migpt/config.js    -> /app/config.js    (ro)
  /opt/migpt/secrets.json -> /app/secrets.json (ro)
  /opt/migpt/data         -> /app/data         (rw)
  /opt/migpt/logs         -> /opt/migpt/logs   (rw)
宿主机服务：wx-relay.service（8092）、migpt-tts.service（8091），均 systemd enabled + Restart=always。

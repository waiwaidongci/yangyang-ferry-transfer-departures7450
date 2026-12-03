# yangyang-ferry-transfer-departures

时刻多路召回与连接排序。服务接收离岛轮渡换乘相关操作，输出标明错过风险的实时联程船次。首船晚到赶不上接驳时，可按码头最晚开船时间为可留船接驳生成并确认留船，确认时刻驱动联程与离港查询，撤班联动撤销、复航需重新确认。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)，留船动作契约见 [留船说明](docs/HOLD.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19416，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。

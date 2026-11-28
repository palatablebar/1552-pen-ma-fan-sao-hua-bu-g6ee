# RE-READ CANVAS运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/coder_lot_print_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/datecode/overview` | 默认额度和样例处置 |
| `POST /api/datecode/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/datecode/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m datecode.entry evaluate --input sample_data/coder_lot_print_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。

## 试扫签单（第 9 环节 `trial_rescan`）

`GET /api/datecode/stages/trial_rescan?capacity=30&strategy=balanced` 返回试扫安排，随额度与策略复算。页面分组给出：

- `trial_reconciliation`：全班额度守恒（已派工位＋试扫扣位＋最终结余＝全班额度）。
- `trial_selections`：入选签单，每笔带动作、用量、原/动作后校准上沿、降幅，以及区余额与全班余额的扣前→扣后。
- `trial_ledger`：分区扣位与余量台账，`试扫前结余 - 试扫扣位 = 试扫后结余`。
- `trial_rejections`：四类拒签与未入选原因码计数。
- `trial_options`：逐单逐联动动作的入选依据，可回查每张单为什么签或不签。

默认额度 12 已被已派工位用尽时，全班结余为 0，试扫签单为空属正常结论；调大额度后才会出现入选单。单据详情中的「联动试扫」展示每个动作的校准缺陷上沿，与签单口径一致。

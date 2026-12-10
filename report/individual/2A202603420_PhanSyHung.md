# Báo cáo Day 24 · Track 3 · Phan Sỹ Hùng · 2A202603420

Fork: https://github.com/KumaMichio/K5-L3A-Track3-Day24-PhanSyHung-2A202603420-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `718e83a` ("Du doan thi nghiem", 2026-12-10 11:25:23 +07:00). Lần chạy thí
nghiệm đầu tiên (`fault=0`) có `at = 2026-12-10T04:25:30Z` = 11:25:30 +07:00, tức sau commit.
Lần `dev` lúc 04:24:49Z là lần chạy khi viết code, không thuộc thí nghiệm.

Cơ sở: lần chạy `--note "dev"` ở `fault=0` có `requests = 398`, `server_calls = 398` (mỗi case
gọi 1–5 tool, không gọi trùng nên không có cache hit). `RetryPolicy` cho tối đa 3 lần thử mỗi
request. Với xác suất lỗi `p` độc lập mỗi lần gọi:

- số retry kỳ vọng mỗi request ≈ `p + p²` (lần thử 2 xảy ra với xác suất `p`, lần 3 với `p²`);
- request thất bại hẳn khi cả 3 lần đều lỗi: xác suất `p³`.

`workflow.py` gọi tool bằng `gateway.try_call`, nên khi một nguồn hết retry, agent tự hạ cấp case
thành `insufficient_evidence` / `needs_investigation` thay vì raise `GatewayError`. Vì vậy
`fallback_cases` của CLI dự đoán bằng 0 ở cả 3 mức; số case bị ảnh hưởng thể hiện ở
`failures.transient` và ở số case bị hạ cấp trong `outputs/`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm; `server_calls = requests ≈ 398` |
| `fault=0.05` | ≈ 21 (398 × 0,0525) | 0 | `p³ = 0,000125` → kỳ vọng 0,05 request thất bại hẳn trên 398: retry che hết |
| `fault=0.2` | ≈ 95 (398 × 0,24) | 0 (nhưng ≈ 3 case bị agent hạ cấp) | `p³ = 0,008` → ≈ 3 request hết 3 lần thử; `try_call` biến chúng thành case `insufficient_evidence` thay vì fallback của CLI |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fallback_cases = 0` ở cả 3 mức và `failures.transient = 3` ở `fault=0.2`: **đúng** như dự đoán.
  3 case bị agent hạ cấp (`L3A_MOCK_010`, `073`, `076`), đúng con số 398 × 0,008 ≈ 3,2.
- `retries` ở `fault=0.05`: dự đoán ≈ 21, đo được 17 (thấp hơn 4). Ở `fault=0.2`: dự đoán ≈ 95,
  đo được 108 (cao hơn 13). Cơ chế dự đoán đúng (`retries ≈ requests × (p + p²)`), phần lệch là
  nhiễu ngẫu nhiên: lỗi được tiêm bằng `random()` của server, độ lệch chuẩn của số retry ở
  `fault=0.2` vào khoảng √(393 × 0,24 × 0,76) ≈ 8,5, nên 108 cách kỳ vọng ≈ 1,5 độ lệch chuẩn.
- Tôi không dự đoán `requests` giảm ở `fault=0.2`: đo được 393 thay vì 398 (ít hơn 5). Lý do: khi
  một tool hết retry, `SourceUnavailable` dừng nhánh của case đó, nên các tool phía sau (payment,
  shipment, policy) không được gọi nữa.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`). Cả 3 lần chạy cùng `workflow_sha = aaf659684194`, 100 case.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `aaf659684194` | 398 | 398 | 0 | 0 | 0 |
| `fault=0.05` | `aaf659684194` | 398 | 415 | 17 | 0 | 0 |
| `fault=0.2` | `aaf659684194` | 393 | 501 | 108 | 3 (`transient`) | 0 |

Lần chạy cuối dùng để chấm: `final`, `fault=0`, 398 request, 398 server call, 0 retry, 0 failure,
0 fallback.

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Ở `fault=0.05`, 17 retry che hết 17 lỗi 503: 0
  failure, 0 case hạ cấp, output giống hệt `fault=0`. Ở `fault=0.2`, 108 retry che phần lớn lỗi
  nhưng 3 request gặp lỗi cả 3 lần (xác suất `0,2³ = 0,008` mỗi request) nên có 3 failure. Vậy
  với `max_attempts = 3`, retry che hoàn toàn ở `fault=0.05`, còn ở `fault=0.2` bắt đầu để lọt
  khoảng 0,8 % request (3/393).
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** `requests` đếm lời
  gọi logic của agent; `server_calls` đếm mọi lần thử thật sự tới server, kể cả lần retry. Không
  có cache hit (mỗi tool gọi tối đa 1 lần mỗi case), nên `server_calls − requests = retries`:
  415 − 398 = 17 ở `fault=0.05`; 501 − 393 = 108 ở `fault=0.2` (lớn hơn 27,5 %). Ở `fault=0`
  hai số bằng nhau (398 = 398).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** CLI
  không ghi fallback nào (0), vì agent dùng `try_call` và tự hạ cấp. 3 case bị hạ cấp:
  `L3A_MOCK_010` (`get_payments` lỗi 3 lần), `L3A_MOCK_073` và `L3A_MOCK_076` (`get_order_items`
  lỗi 3 lần). Ở `fault=0` chúng là `unavailable_order_paid` (hoàn 1528,99 BRL),
  `unsupported_claim` và `valid_split_payment`. Ở `fault=0.2` cả 3 thành `insufficient_evidence`
  / `needs_investigation`, confidence 0,2, refund 0, cause `SOURCE_UNAVAILABLE_<TOOL>`, chỉ trích
  ref đã nhận thật. Kết luận không bị đoán bừa, nhưng 3 case này sẽ mất điểm nghiệp vụ; vì vậy
  lần chạy cuối (`final`) chạy lại ở `fault=0`.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Naive crash ở 8/11 kịch bản; resilient không crash kịch bản nào (7 OK, 4 FALLBACK có kiểm soát).

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive crash ngay ở lời gọi thứ 1 (`RuntimeError: ... 503 service
  unavailable`). Resilient: `classify()` thấy marker `503` trong `TRANSIENT_MARKERS` nên xếp
  `ErrorKind.TRANSIENT`; `_call_with_retry` chờ `RetryPolicy.delay()` (backoff mũ + jitter) rồi
  thử lại, thành công ở lần 3: 4 lời gọi, 2 retry, kết quả OK. Đây chính là cơ chế đã che 17
  lỗi ở `fault=0.05` trong mục 1.
- `duplicate_calls`: naive gửi 5 lời gọi tới server, mỗi lời gọi sinh một `evidence_ref` mới.
  Resilient chỉ gửi 2: `idempotency_key(case_id, tool, args)` cùng cache `_results` và
  `_inflight` (join lời gọi đang chạy) gộp 3 lời gọi trùng (`dedup = 3`).

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.
Ref lấy từ lần chạy `final`.

### 3.1 Một case `insufficient_evidence`

**`L3A_MOCK_007`**: "I paid for order 17730abf… and never heard back. What happened?"

- coordinator → order-agent (`LOOKUP_ORDER`); order-agent gọi `get_order` → ref
  `ev_MOCK_SVS223p48M8f7-MiGpto_wd5QoIaa1lT`, `data = {"found": false}`, warning "entity not found
  in source system". Order-agent bàn giao `ORDER_NOT_FOUND`; không agent nào khác được giao việc
  vì không có đơn để tra payment hay shipment.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,4, refund 0, cause
  `ORDER_NOT_FOUND`, hành động `ESCALATE_TO_MANUAL_REVIEW`, trích đúng 1 ref trên. Verifier: PASS.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence **nói ngược** lời khách
  (ví dụ có đơn, đã giao đúng hạn). Ở đây không có bản ghi nào để đối chiếu: khách nói đã trả
  tiền, nhưng không có đơn và không có payment để xác nhận hay bác bỏ. Bằng chứng duy nhất là sự
  vắng mặt (`found=false`), nên chỉ được kết luận "không đủ evidence". Tôi chọn confidence 0,4
  (cao hơn mức fallback 0,2) vì sự vắng mặt là quan sát chắc chắn, nhưng vẫn ≤ 0,5 theo invariant
  của verifier. 9/100 case rơi vào nhánh này (007, 019, 027, 028, 031, 036, 042, 061, 079).

### 3.2 Một case có `data_conflicts`

**`L3A_MOCK_021`**: "Order be8e8221… arrived 22 days late. I want compensation."

- order-agent: `get_order` (`ev_MOCK_nbq3SUKC-Ns6DOKfBdK6HpcX6EPSV1a7`): ngày hẹn
  `2017-12-18`, `order_delivered_customer_date = 2018-01-08 17:35:24`; `get_order_items`
  (`ev_MOCK_m1kSNUvS9sSiQOqYlimoepMZ-6Lu-iQy`): 1 item, `shipping_limit_date 2017-12-04
  03:31:44`, freight 14,10.
- shipment-agent: `get_shipment` (`ev_MOCK_Rku35w3QovD8wdMHu3MLrN6yeIDmE6MS`):
  `delivered_at = 2018-01-09 19:35:24` (lệch 1 ngày 2 giờ so với order), `handed_to_carrier_at
  2017-11-29 18:59:01`, carrier `carrier_loggi`.
- Xung đột `delivery_date` giữa order và shipment → policy-agent gọi `get_policy("data_sources")`
  (`ev_MOCK_CE5Cl_cHRpkgufHkzvtiKKPEKYybipSd`): "Carrier tracking (shipment) is authoritative over
  the order record." → chọn `shipment`, ghi `data_conflicts = [{field: delivery_date, sources:
  [order, shipment], selected_source: shipment, resolution_code:
  CARRIER_TRACKING_AUTHORITATIVE}]`.
- policy-agent gọi `get_policy("late_delivery")` (`ev_MOCK_J02yieElFJ-ZlBan8stXRA276oAsTmnB`):
  trễ khi ngày giao > ngày hẹn; bồi thường = tổng `freight_value`; seller chịu khi bàn giao sau
  `shipping_limit_date`.
- Kết luận: 2018-01-09 > 2017-12-18 nên trễ (22 ngày lịch, khớp lời khách, nhưng tôi không dùng số
  khách nói). Bàn giao 2017-11-29 trước hạn 2017-12-04 nên **lỗi vận chuyển**:
  `late_delivery_logistics`, `action_required`, hoàn 14,10 BRL (`LATE_DELIVERY_FREIGHT_REFUND`,
  entity = order_id), bên chịu `logistics_provider carrier_loggi`, confidence 0,85 (thấp hơn
  0,92 vì hai nguồn lệch). Ở case này xung đột không đổi kết luận (cả hai ngày đều sau ngày hẹn),
  nhưng ở case `L3A_MOCK_063` thì có: theo order thì giao ngày 08-01, theo shipment ngày 08-03,
  và chỉ dùng đúng nguồn mới tính đúng số ngày trễ. 6 case có xung đột: 021, 022, 046, 063, 092, 094.

### 3.3 Một case bạn làm sai hoặc không chắc

**`L3A_MOCK_005`**: "Order 68664ce4…: item out of stock and I was charged anyway."

- order-agent: `get_order` (`ev_MOCK_5f0w5Ddi2AEtyC5_VNGuxh5NgWsuUYBf`): `order_status =
  unavailable`; `get_order_items` (`ev_MOCK_XFgh8DaGe5M-vCO6fHtJ7HH4-kUiShld`): `items: []`.
- refund-agent: `get_refunds`: không có refund → `NO_REFUND_ISSUED`. payment-agent: `get_payments`
  (`ev_MOCK_cVcd3qs1If68guNIAnlTSW31EwKlMdzE`): 1 capture 245,66 BRL. policy-agent:
  `get_policy("refund")` (`ev_MOCK_RqnStWfgVgPhNQIexrp-NlLj7MxIUM6y`): "Refund the full amount
  captured", `refund_line_entity = order_id`.
- Kết luận: `unavailable_order_paid`, hoàn 245,66 BRL, confidence 0,92.
- **Điều tôi không chắc là bên chịu trách nhiệm.** Hết hàng thường là lỗi seller, nhưng đơn
  `unavailable` trả `items: []`, nên không có `seller_id` nào trong evidence. Theo GUIDE, tôi để
  `seller_ids` rỗng và không gọi `get_seller` với id đoán, rồi ghi bên chịu là `platform` với
  `party_id = null`. Nếu đáp án mong đợi `seller` (kể cả `party_id = null`), cả 9 case
  `unavailable_order_paid` sẽ mất điểm ở phần responsible party, dù đúng `primary_issue` và số
  tiền. Cách sửa nếu có phản hồi từ scorer: đổi thành `{"party_type": "seller", "party_id": null}`
  và xem điểm consistency có giảm không. Một điểm không chắc khác: confidence 0,92 cho mọi case
  "luật xác định" là mức tôi tự chọn, chưa hiệu chỉnh trên dữ liệu có đáp án.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | 100 case chia đều 9 case cho mỗi loại (10 cho `canceled_order_paid`), mỗi case chỉ có đúng một bất thường (refund, capture trùng, thu thừa…). Bộ luật cây quyết định của tôi đạt phân bố sạch này nhờ giả định "một case, một vấn đề"; dữ liệu thật có đơn vừa trễ vừa thu thừa sẽ bị bỏ sót vấn đề thứ hai. |
| Lời khiếu nại sinh từ mẫu câu | 100 lời khách chỉ dùng 26 mẫu câu tiếng Anh cố định (sau khi thay order_id và số tiền), nên 2 regex (`DELIVERY_WORDS`, `PAYMENT_WORDS`) định tuyến đúng cả 100/100 case. Với tin nhắn thật, nhiều ngôn ngữ, mơ hồ, việc định tuyến sẽ sai và cần LLM có rule fallback; không thể suy ra độ chính xác 100 % ở đây cho hệ thật. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, đều theo xác suất `p` trên mọi tool. Vì vậy công thức `p + p²` dự đoán đúng retry (108 so với ≈ 95 ở `fault=0.2`). Lỗi thật thường đến theo cụm (outage vài phút), khi đó 3 lần retry trong vài giây sẽ thất bại đồng loạt và số case hạ cấp lớn hơn nhiều so với 3/100. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm đo mức khớp với nhãn của người ra đề (ví dụ bên chịu trách nhiệm của đơn `unavailable`, mục 3.3), không đo việc khách hàng có hài lòng không. Một lựa chọn nghiệp vụ hợp lý nhưng khác nhãn vẫn bị tính sai, nên điểm cao chưa chứng minh được quyết định đúng với một sàn thật. |

## 5. Ghi nhận hỗ trợ

- **AI**: Claude Code (Claude Opus 5.5). Phần được hỗ trợ: dựng môi trường (venv, tải dữ liệu
  Kaggle, `build-world`), đọc dữ liệu qua MCP để hiểu 11 loại vấn đề, viết bản đầu của
  `workflow.py` (coordinator, specialist agent, verifier), soạn `ARCHITECTURE.md`, công thức dự
  đoán retry, chạy thí nghiệm và soạn báo cáo. Học viên chịu trách nhiệm đọc lại và giải thích được từng nhánh quyết
  định trong `workflow.py` khi coach hỏi.
- **Tài liệu**: `README.md`, `docs/GUIDE.md` (11 loại vấn đề, luật bàn giao theo giờ, ngày lịch,
  đơn `unavailable`), `docs/resilience.md`, `docs/mock-server.md`, `RUBRIC.md`, `RULES.md`,
  schema `contracts/schemas/l3a-output-v2.schema.json`, và nội dung `get_policy` của 5 topic;
  cho bonus: `docs/advanced/01-mcp-apps.md`, `docs/advanced/02-ag-ui.md`, đặc tả ext-apps
  (<https://github.com/modelcontextprotocol/ext-apps>, dùng `examples/basic-host` làm host demo).
- **Người đã trao đổi**: không trao đổi với học viên khác.

## 6. Bonus

Code trong [`advanced/`](../../advanced/README.md), cách chạy và trả lời câu hỏi thảo luận ở
`advanced/README.md`. `pytest -q advanced`: 18 test PASS (11 MCP Apps + 7 AG-UI). Cả hai bài
không sửa `solve_case`, `outputs/` hay `traces/trace.jsonl`.

### 6.1 MCP Apps: `case-review` (`advanced/mcp_apps/`)

- Tool `review_case(case_id)` gắn `_meta.ui.resourceUri = ui://case-review/review.html`; resource
  trả MIME `text/html;profile=mcp-app`. `structuredContent` gồm assessment, refund và
  `refund_lines`, `responsible_parties`, `data_conflicts`, timeline trace, và mỗi `evidence_ref`
  kèm agent đã `tool_result_consumed` nó (hoặc "không liên kết"). Vẫn trả `content` dạng text.
- `flag_case` có `visibility=["app"]`, ghi `review/flags.jsonl`, idempotent: 2 lần cùng
  `(case_id, reason_code)` chỉ có 1 dòng, kể cả 5 lời gọi đồng thời (có `asyncio.Lock`).
  `list_cases` và `list_flagged` cho model.
- `case_id` như `../secrets` bị từ chối (5 dạng path traversal được test); `reason_code` theo
  `^[A-Z][A-Z0-9_]{2,79}$`.
- Test: client in-process `from mcp import Client`, gồm `list_tools` có `_meta.ui`, `read_resource`
  đúng MIME, phát hiện ref không liên kết, path traversal, idempotent, không đổi `outputs/`.
- Demo trong host **`examples/basic-host` của repo ext-apps** (host chính thức, iframe sandbox 2
  lớp): duyệt 3 case `L3A_MOCK_007` (`insufficient_evidence`), `L3A_MOCK_021` (có
  `data_conflicts`), `L3A_MOCK_005` (case không chắc ở mục 3.3) và đánh dấu `L3A_MOCK_005` là
  `NEEDS_HUMAN_APPROVAL` từ trong UI (View → Host `tools/call` → server). Kết quả:
  `review/flags.jsonl` có đúng 1 dòng. Ở cả 3 case, số ref "không liên kết" là 0.

![case-review trong basic-host: L3A_MOCK_021, xung đột delivery_date](../../advanced/mcp_apps/screenshots/mcp-apps-2-L3A_MOCK_021.png)

![case-review trong basic-host: L3A_MOCK_005 đã đánh dấu NEEDS_HUMAN_APPROVAL](../../advanced/mcp_apps/screenshots/mcp-apps-3-L3A_MOCK_005.png)

### 6.2 AG-UI: điều tra theo thời gian thực (`advanced/agui/`)

- Backend Starlette `POST /agent` (SSE qua `ag_ui.encoder.EventEncoder`). `solve_case` thật chạy
  với `ObservingGateway` (mỗi lời gọi MCP thành `TOOL_CALL_START/ARGS/END/RESULT`, kết quả chỉ là
  `{evidence_ref, domain, found, attempts}`) và `ObservingTrace` (`task_assigned`/`handoff` thành
  `STEP_STARTED`/`STEP_FINISHED`; mỗi event thành `STATE_DELTA add /timeline/-`). Trace demo ghi
  vào `traces/agui-trace.jsonl`.
- Frontend `index.html` không framework: tự parse SSE từ `fetch` và tự áp JSON Patch. Chat trả lời
  chỉ từ output của thread, qua `llm_gateway` với rule fallback.
- Test (7): thứ tự event đúng mọi quy tắc (một tool lỗi 503 rồi retry, thấy `attempts = 2`);
  `STATE_SNAPSHOT` + mọi `STATE_DELTA` cho `status = "done"`, đúng `output.case_id`, timeline có
  đủ 5 loại event bắt buộc; câu hỏi tiếp trong cùng `threadId` được trả lời từ output (56,47 BRL,
  `platform`, ref), thread khác không thấy; solver ném `NotImplementedError` / `RuntimeError` thì
  kết thúc bằng `RUN_ERROR`.
- Demo với `mock-server --fault-rate 0.05`: `L3A_MOCK_013` có `get_order` bị lỗi 503 một lần, UI
  hiện `2 (retry ×1)`, `requests = 4`, `server_calls = 5`, `retries = 1`, vẫn hoàn tất
  `duplicate_charge` hoàn 126,33 BRL. Sau đó hỏi 3 câu trong chat.

![AG-UI: timeline, tool call bị retry, chat](../../advanced/agui/screenshots/agui-chat.png)

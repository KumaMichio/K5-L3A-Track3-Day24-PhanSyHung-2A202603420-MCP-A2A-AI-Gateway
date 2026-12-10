# Bài nâng cao (bonus) · Day 24 · Track 3

Hai bài theo [docs/advanced/](../docs/advanced/). Cả hai **không sửa** `solve_case`, `outputs/`
hay trace nộp bài. Mọi lệnh chạy từ thư mục gốc fork, trong `.venv`.

```sh
pip install -e ".[dev,advanced]"
pytest -q advanced            # 18 test: 11 MCP Apps + 7 AG-UI
```

Máy bị Windows Application Control chặn `day24.exe`: thay `day24 <lệnh>` bằng
`python -m student_agent.cli <lệnh>`.

## 1. MCP Apps: `case-review` (`advanced/mcp_apps/`)

| File | Nội dung |
|---|---|
| `case_review.py` | MCP server `case-review`: `review_case` (UI `ui://case-review/review.html`), `flag_case` (`visibility=["app"]`, idempotent, ghi `review/flags.jsonl`), `list_cases`, `list_flagged` |
| `review.html` | View tự chứa: JSON-RPC qua `postMessage` (`ui/initialize` → `ui/notifications/initialized` → nhận `tool-input`/`tool-result` → `tools/call` `flag_case` → `size-changed`); chỉ nhận message từ `window.parent`; render bằng `textContent` |
| `test_case_review.py` | Test bằng client in-process `from mcp import Client` |
| `demo_capture.py` | Playwright + Edge điều khiển ext-apps `basic-host`, chụp màn hình |
| `screenshots/` | Ảnh demo trong `basic-host`: 3 case đã duyệt, đánh dấu 1 case |

Server chỉ **đọc** `outputs/` và `traces/trace.jsonl`; không gọi Evidence Gateway, không tạo ref.
`case_id` được kiểm bằng `CASE_ID_PATTERN` trước khi đọc file (`../secrets` bị từ chối),
`reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`. `review_case` liệt kê từng `evidence_ref` cùng agent
đã `tool_result_consumed` nó, hoặc `"không liên kết"`. Tool UI vẫn trả `content` dạng text.

Chạy demo (cần `outputs/` từ `day24 run`):

```sh
python advanced/mcp_apps/case_review.py --port 3001 --allow-origin http://localhost:8080
# repo https://github.com/modelcontextprotocol/ext-apps, examples/basic-host:
npm install                     # ở gốc repo ext-apps
cd examples/basic-host && npm run build
SERVERS='["http://localhost:3001/mcp"]' bun serve.ts     # http://localhost:8080
python advanced/mcp_apps/demo_capture.py                  # tuỳ chọn: chụp ảnh tự động
```

Trong `basic-host`: chọn server `case-review`, tool `review_case`, input `{"case_id": "L3A_MOCK_021"}`,
bấm **Call Tool**; trong UI bấm **Flag case**.

**Câu hỏi thảo luận**

1. *Vì sao tách server duyệt khỏi Evidence Gateway?* Hai vai trò khác nhau. Gateway là nguồn
   evidence có audit: mọi lời gọi sinh `evidence_ref` mới và được ghi audit theo key của học viên.
   Server duyệt chỉ đọc kết quả đã chốt và ghi cờ của con người. Gộp lại thì UI duyệt có quyền gọi
   tool dữ liệu (sinh ref thừa, lẫn vào audit), và một lỗi ở UI có thể chạm vào nguồn sự thật.
   Tách ra thì quyền tối thiểu: `case-review` không có quyền gì với dữ liệu gốc.
2. *Khi nào nên để con người duyệt trước khi hoàn tiền?* Khi `confidence` thấp (ví dụ < 0,8),
   khi số tiền lớn (ví dụ > 500 BRL như `L3A_MOCK_010`, 1528,99 BRL), khi có `data_conflicts`
   (kết luận phụ thuộc luật chọn nguồn), khi có ref "không liên kết", và với mọi case
   `needs_investigation`.
3. *Dữ liệu nào không được đi qua `postMessage`?* Khoá và token (`MCP_API_KEY`,
   `ANTHROPIC_API_KEY`, nội dung `.env`), prompt và chain-of-thought, và dữ liệu cá nhân thô của
   khách không cần cho việc duyệt (địa chỉ, thông tin thẻ). View chỉ nhận đúng
   `structuredContent` của `review_case`, tức output đã chốt và metadata của trace.

## 2. AG-UI: điều tra theo thời gian thực (`advanced/agui/`)

| File | Nội dung |
|---|---|
| `agui_server.py` | Backend Starlette: `POST /agent` nhận `RunAgentInput`, trả SSE (`ag_ui.encoder.EventEncoder`); `ObservingGateway` + `ObservingTrace` bọc `solve_case` thật |
| `index.html` | Frontend 2 khung (timeline + chat), tự parse SSE từ `fetch` (`ReadableStream`) và tự áp JSON Patch |
| `test_agui.py` | Test thứ tự event, dựng lại state, chat cùng `threadId`, `RUN_ERROR` |
| `demo_capture.py` | Playwright + Edge: chạy case tới khi thấy retry, rồi hỏi 3 câu |
| `screenshots/` | Ảnh timeline có retry và chat |

Ánh xạ sự kiện:

- mỗi lời gọi MCP: `TOOL_CALL_START` → `TOOL_CALL_ARGS` → `TOOL_CALL_END` → `TOOL_CALL_RESULT`,
  kết quả chỉ gồm `{evidence_ref, domain, found, attempts}` (`attempts > 1` nghĩa là retry);
- `task_assigned` → `STEP_STARTED(target)`; `handoff` agent → coordinator → `STEP_FINISHED`;
  coordinator → verifier mở bước `verifier`, `verification_completed` đóng bước đó;
- mỗi trace event → `STATE_DELTA add /timeline/-`; output → `replace /output`, `replace /status`;
- lỗi của solver (kể cả `NotImplementedError`) → `RUN_ERROR`, không gửi gì sau đó.

Trace của demo ghi vào `traces/agui-trace.jsonl`, không trộn vào `traces/trace.jsonl`; output của
demo chỉ giữ trong bộ nhớ, không ghi `outputs/`. Chat trả lời chỉ từ output của thread: đi qua
`llm_gateway.LLMGateway` với `fallback` là luật (không cấu hình LLM thì luôn dùng luật).

Chạy demo:

```sh
day24 mock-server --fault-rate 0.05      # terminal 1
python advanced/agui/agui_server.py      # terminal 2 → http://127.0.0.1:8003
python advanced/agui/demo_capture.py     # tuỳ chọn: chụp ảnh tự động
```

**Câu hỏi thảo luận**

1. *Vì sao `TOOL_CALL_RESULT` chỉ mang tóm tắt?* Frontend chỉ cần biết lời gọi thành công, ref
   nào, có retry không. Gửi toàn bộ `data` sẽ đẩy dữ liệu khách hàng (customer_id, giá, thanh toán)
   ra trình duyệt, nơi không kiểm soát được (devtools, extension, log), và làm stream nặng hơn.
   Evidence đầy đủ vẫn nằm ở server và audit.
2. *`STATE_SNAPSHOT` hay `STATE_DELTA`?* Delta cho cập nhật nhỏ, thường xuyên (mỗi trace event).
   Gửi lại snapshot khi bắt đầu một lần chạy mới (state cũ không còn đúng), khi client kết nối lại
   hoặc nghi lệch state (mất event, patch lỗi), hoặc khi số delta tích luỹ lớn hơn chính state.
3. *Người dùng đóng tab giữa chừng?* Starlette huỷ generator SSE; khối `finally` trong
   `_investigate` huỷ task đang chạy `solve_case`, nên không gọi thêm MCP cho người đã rời đi.
   `ResilientGateway` mới tạo cho mỗi lần chạy nên không để lại cache. Nếu cần cho phép quay lại
   xem kết quả, nên cho chạy tiếp, lưu output theo `threadId` và gửi `STATE_SNAPSHOT` khi kết nối
   lại.

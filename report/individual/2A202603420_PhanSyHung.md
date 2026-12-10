# Báo cáo Day 24 · Track 3 · Phan Sỹ Hùng · 2A202603420

Fork: https://github.com/KumaMichio/K5-L3A-Track3-Day24-PhanSyHung-2A202603420-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: (mã commit có message "Du doan thi nghiem", xem `git log`)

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

<điền đối chiếu>

## 1. Thí nghiệm độ bền

<điền sau khi chạy>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

## 3. Phân tích 3 case

<điền>

## 4. Giới hạn

<điền>

## 5. Ghi nhận hỗ trợ

<điền>

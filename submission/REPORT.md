# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Hoàng · MSSV: 2A202603447 · Máy đo: AMD Ryzen 5 7500F (6 lõi / 12 luồng), Windows 11 Pro 10.0.26200, Python 3.11.9 (theo `meta.python` trong `results/*.json`)

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Số "trước" lấy từ `results/before/` (policy khởi đầu, chạy bằng `--out results/before`).

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT.

| SLI | Định nghĩa (sự kiện tốt / tổng sự kiện) | SLO |
|---|---|---|
| Khả dụng | request `/chat` có `status == 200` / mọi request có API key hợp lệ, đo tại gateway | 99% trong 30 ngày |
| Độ trễ token đầu (TTFT) | request thành công có `ttft_ms ≤ 800` / request thành công; `ttft_ms` tính từ lúc gateway nhận request nên gồm cả xếp hàng, retry, backoff | p95 ≤ 800 ms |
| TPOT (theo dõi, chưa ký SLO) | `tpot_ms` p95 | dashboard, không page |

Tôi không gộp TTFT và TPOT thành một "latency" vì hai số do hai cơ chế khác nhau quyết định và được sửa bằng hai đòn bẩy khác nhau. TTFT là thời gian chờ trước khi người dùng thấy chữ đầu tiên: gồm hàng đợi decode slot, retry/backoff và prefill. Đây là thứ gateway điều khiển được (shedding, bucket, fallback) và là thứ khách CSKH cảm nhận "agent có phản hồi không". TPOT là tốc độ sinh token, do model và phần cứng quyết định (`main-large` ≈ 8 ms/token, `fallback-small` ≈ 4 ms/token). Gộp lại thành `total_ms` thì độ dài câu trả lời chi phối: ở baseline `total_ms` p50 = 375 ms trong khi TTFT p50 chỉ 125 ms, nên một câu trả lời dài (nhiều token) sẽ trông như "chậm" dù người dùng đã thấy chữ ngay. Ngược lại, khi hàng đợi phình, TTFT tăng vọt mà TPOT gần như không đổi (`tpot_ms` p50 = 8,06 ms, p95 = 8,58 ms trong `results/baseline.json`), nên một con số gộp sẽ che mất tín hiệu quá tải.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`.

Tôi đọc `results/baseline.requests.jsonl` (137 dòng, 137 có `status == 200`), lấy `ttft_ms` của request thành công, sắp xếp và lấy phần tử thứ `int(0.95 · n)` theo đúng cách nearest-rank mà gateway dùng (`pct` trong `vlab/gateway.py`):

```python
rs = [json.loads(l) for l in open("results/baseline.requests.jsonl", encoding="utf-8")]
t = sorted(r["ttft_ms"] for r in rs if r["status"] == 200)
p95 = t[min(len(t) - 1, int(0.95 * len(t)))]
```

| Số | Tự tính | `results/baseline.json` |
|---|---:|---:|
| p50 TTFT | 125,0 ms | 125,0 ms |
| p95 TTFT | 172,0 ms | 172,0 ms |
| p99 TTFT | 218,0 ms | 218,0 ms |
| TPOT p50 / p95 | 8,06 / 8,58 ms | 8,06 / 8,58 ms |

Khớp hoàn toàn. Kiểm thêm bằng `statistics.quantiles(t, n=100, method="inclusive")[94]` cũng ra 172,0 ms, vì với n = 137 các mẫu quanh p95 trùng giá trị. Lệch có thể xảy ra nếu (1) tính cả request lỗi (TTFT `null`), (2) dùng nội suy tuyến tính thay cho nearest-rank khi mẫu nhỏ, hoặc (3) dùng trung bình: mean = 129,2 ms trông đẹp nhưng che đuôi. Ghi chú: mọi `ttft_ms` trên máy tôi đều là số nguyên ms với bước ~15–16 ms, vì `time.monotonic()` trên Windows có độ phân giải ~15,6 ms; sai số này nhỏ so với ngưỡng 800 ms nhưng cần biết khi so số giữa các máy. Baseline đạt SLO: `meets_slo = true`, `success_rate = 1.0`, `good_rate = 1.0`.

**A3.** Error budget 30 ngày.

- Theo thời gian: 30 × 1 440 = 43 200 phút; budget = (1 − 0,99) × 43 200 = **432 phút** (7,2 giờ) được phép "hỏng hoàn toàn".
- Theo request ở 300 req/phút: 300 × 43 200 = 12 960 000 request/30 ngày; budget = 1% = **129 600 request lỗi**. Tương đương 4 320 request lỗi/ngày nếu tiêu đều, hay 3 request lỗi/phút.
- Hệ quả để làm cảnh báo (Phần E): một sự cố 100% lỗi ở 300 req/phút đốt 300 request/phút, tức hết budget 30 ngày sau 432 phút; một sự cố 25% lỗi (burn 25×) hết budget sau ~29 giờ.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook. Mỗi dòng cộng dồn thay đổi lên dòng trên và được chạy bằng `python lab.py chaos --out results/steps/<bước>`; ô là `success_rate / ttft_ms.p95 (ms) / amplification`.

| Thay đổi (thư mục kết quả) | errors | outage | ratelimit |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 157 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 172 / 1,0 |
| + `is_retryable` = {429, 502, 503, 504}, `max_attempts` = 3, retry tức thời (`steps/b1-retry-no-backoff`) | 0,9855 / 156 / 1,275 | 0,0 / – / **3,0** | 0,8519 / 203 / 1,296 |
| + `backoff_delay`: full jitter base 50 ms, cap 250 ms, chờ `retry-after` khi có (`steps/b2-backoff-jitter`) | 1,0 / 235 / 1,29 | 0,0 / – / 3,0 | 0,9136 / **2156** / 1,321 |
| + `CircuitBreaker` 5 lỗi liên tiếp, mở 2 s (`steps/b3-breaker`) | 1,0 / 250 / 1,29 | 0,0 / – / **0,304** | 0,9136 / 2156 / 1,296 |
| + `fallback_model` = `fallback-small` (`steps/b4-fallback`) | 1,0 / 235 / 1,29 | **1,0** / 234 / 1,304 | 0,9259 / 2172 / 1,444 |
| + bỏ 429 khỏi `is_retryable` (`steps/b5-no-retry-429`) | 1,0 / 250 / 1,29 | 1,0 / 204 / 1,304 | 0,8519 / 172 / 1,074 |
| **Bản nộp** (`results/chaos.json`) | **1,0 / 250 / 1,29** | **1,0 / 234 / 1,304** | **0,8519 / 157 / 1,074** |

Đọc bảng theo cơ chế:

- **Retry tức thời** cứu `errors` (0,7681 → 0,9855, vì 3 lần cùng gặp 503 ngẫu nhiên chỉ 0,2³ = 0,8%), nhưng ở `outage` nó là retry storm thuần tuý: `amplification` = 3,0, tức provider đang chết nhận gấp ba tải mà success vẫn 0.
- **Backoff + full jitter** đưa `errors` lên 1,0 vì lần retry rơi vào thời điểm khác, đổi lại p95 TTFT tăng 157 → 235 ms (vẫn rất xa 800 ms nhờ cap 250 ms). Nó không giảm được khuếch đại ở `outage`: backoff chỉ giãn retry theo thời gian, không giảm số retry.
- **Circuit breaker** là thứ cắt tải: sau 5 lỗi liên tiếp `allow()` trả False, request không chạm `main-large` nữa, `amplification` ở `outage` 3,0 → 0,304. Nhưng một mình breaker chỉ biến lỗi chậm thành lỗi nhanh (`breaker_open`).
- **Fallback** biến lỗi nhanh đó thành thành công: `outage` 0,0 → 1,0, `fallback_share` = 1,0. Trong `results/chaos-outage.requests.jsonl` có 62 request `attempts = 1` (đi thẳng sang `fallback-small` khi breaker mở) và 7 request `attempts = 4` (3 lần ở `main-large` + 1 lần fallback): 2 request đầu tiên trước khi breaker mở, còn lại là các probe half-open mỗi 2 s. Đó là toàn bộ 0,304 lần gọi thừa mỗi request.
- `errors` có `fallback_share` = 0 và mọi request đều phục vụ bởi `main-large`: với 20% lỗi ngẫu nhiên hiếm khi có 5 lỗi liên tiếp nên breaker không mở oan; phân bố `attempts` là 54 × 1, 10 × 2, 5 × 3 lần.

Ngưỡng CP2: `errors.success_rate` = 1,0 ≥ 0,97, `outage.success_rate` = 1,0 ≥ 0,95, `amplification` 1,29 và 1,304 ≤ 1,6.

**B2.** Status được retry và lý do.

Tôi retry **502, 503, 504**: đó là lỗi tạm thời phía server (stream đứt, quá tải hoặc model sập, hết thời gian). Gửi lại đúng request đó vài trăm ms sau có xác suất thành công độc lập với lần trước, như dòng `errors` cho thấy. Request chat chỉ đọc, không có tác dụng phụ ngoài chi phí token, nên retry an toàn về idempotency.

Tôi không retry các 4xx khác vì chúng là lỗi xác định: cùng input thì cùng kết quả. 400 (body sai, `unknown model`) hay 401/403 (key sai, hết quyền) retry 3 lần thì cả 3 lần đều hỏng. Hại: (1) nhân tải provider đúng ×3 mà không cứu được request nào (giống dòng `b1` ở `outage`: amplification 3,0, success 0); (2) kéo dài TTFT/thời gian chờ của chính request đó thêm backoff trước khi trả cùng một lỗi; (3) với 401, đập liên tục bằng key sai có thể làm provider coi là tấn công và khoá key, kéo theo cả tenant hợp lệ; (4) breaker đếm các lỗi đó là "model hỏng" rồi mở oan, đẩy mọi tenant sang fallback dù model vẫn khoẻ. 429 là trường hợp riêng, xem B3.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`.

Ở kịch bản này ITPM bị cắt còn 15 000 token/phút/key. Mỗi request có 72 input token (`gen_ai.usage.input_tokens` trong `results/chaos-ratelimit.spans.jsonl`), nên key chỉ chịu được ~250 token/s ÷ 72 ≈ 3,5 req/s trong khi `shop` gửi 8 req/s. `retry-after` provider trả luôn ≥ 1 s (`max(1, round(wait))`).

| Lựa chọn | success | good_rate | p95 TTFT | amplification |
|---|---:|---:|---:|---:|
| Chờ đúng `retry-after` rồi retry (`steps/b4-fallback`) | 0,9259 | 0,8025 | 2172 ms | 1,444 |
| Không retry 429, trả lỗi ngay (`steps/b5-no-retry-429`) | 0,8519 | 0,8519 | 172 ms | 1,074 |

Chờ `retry-after` cứu thêm ~7 điểm `success_rate` nhưng mọi request được cứu đều có TTFT ≥ 1 s, tức vi phạm SLO độ trễ; p95 TTFT nhảy lên 2172 ms và `good_rate` (thành công **và** trong 800 ms) còn **giảm** từ 0,8519 xuống 0,8025, vì các request chờ còn chiếm luồng và dồn vào các giây sau. Retry 429 sớm hơn `retry-after` thì vô ích (bucket chưa nạp lại) và chỉ tăng tải.

Tôi chọn **không retry 429 ở gateway**: với agent CSKH tương tác, trả lỗi nhanh để client hiển thị "thử lại sau" tốt hơn bắt khách nhìn màn hình trống 2 s, và gateway không đốt thêm quota của key. Fallback cũng không cứu được vì bucket ITPM tính theo key, không theo model (6 request có `reason = breaker_open` trong `results/chaos-ratelimit.requests.jsonl`: breaker `main-large` mở vì 429 bị đếm là lỗi, sang `fallback-small` vẫn 429). Cách sửa đúng cho 429 là ngoài policy retry: xin nâng ITPM hoặc tách key theo tenant, rút gọn prompt (ít input token hơn), và đặt token bucket ở gateway theo **input token** thấp hơn quota provider để từ chối trước khi provider phải trả 429. Hạn chế đã biết: gateway khoá không chuyển `retry-after` cho client, và breaker đếm 429 là lỗi model; bản production nên tách hai việc này.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`: _(điền)_

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau: _(điền)_

**C3.** Token bucket khi có nhiều replica và bản production: _(điền)_

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered: _(điền)_

**D2.** Kiểm Little's law: _(điền)_

**D3.** Số replica cho 60 req/s và giả định: _(điền)_

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule: _(điền)_

**E2.** Runbook cảnh báo page nhanh: _(điền)_

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang): _(điền)_

## Ghi chú dùng AI

_(điền)_

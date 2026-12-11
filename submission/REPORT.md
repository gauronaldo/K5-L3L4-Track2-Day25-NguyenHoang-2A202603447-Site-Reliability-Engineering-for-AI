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

Tôi không gộp TTFT và TPOT vì chúng do hai cơ chế khác nhau quyết định và được sửa bằng hai đòn bẩy khác nhau. TTFT là thời gian người dùng chờ trước chữ đầu tiên: hàng đợi decode slot, retry/backoff, prefill. Gateway điều khiển được nó (shedding, bucket, fallback). TPOT là tốc độ sinh token, do model và phần cứng quyết định (`main-large` ≈ 8 ms/token). Bằng chứng: khi quá tải ở `results/before/fairness.json`, TTFT p50 của `shop` tăng từ 125 ms lên 6 750 ms nhưng TPOT p50 chỉ đổi từ 8,06 lên 8,55 ms (`results/baseline.json`). Gộp thành `total_ms` thì độ dài câu trả lời chi phối (baseline `total_ms` p50 = 375 ms so với TTFT p50 = 125 ms) và che mất tín hiệu quá tải.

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

Khớp hoàn toàn (`statistics.quantiles(..., method="inclusive")` cũng ra 172,0 ms). Lệch có thể xảy ra nếu tính cả request lỗi (TTFT `null`), dùng nội suy thay cho nearest-rank khi mẫu nhỏ, hoặc dùng trung bình (129,2 ms, che đuôi). Mọi `ttft_ms` trên máy tôi là bội của ~15,6 ms vì đó là độ phân giải `time.monotonic()` trên Windows; sai số nhỏ so với 800 ms nhưng cần biết khi so giữa các máy. Baseline đạt SLO: `meets_slo = true`, `success_rate = 1.0`.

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
| **Bản nộp**, thêm bucket + shedding Phần C (`results/chaos.json`) | **1,0 / 266 / 1,29** | **1,0 / 203 / 1,304** | **0,8519 / 157 / 1,074** |

Đọc bảng theo cơ chế:

- **Retry tức thời** cứu `errors` (0,7681 → 0,9855, vì 3 lần cùng gặp 503 ngẫu nhiên chỉ 0,2³ = 0,8%), nhưng ở `outage` nó là retry storm thuần tuý: `amplification` = 3,0, tức provider đang chết nhận gấp ba tải mà success vẫn 0.
- **Backoff + full jitter** đưa `errors` lên 1,0 vì lần retry rơi vào thời điểm khác, đổi lại p95 TTFT tăng 157 → 235 ms (vẫn rất xa 800 ms nhờ cap 250 ms). Nó không giảm được khuếch đại ở `outage`: backoff chỉ giãn retry theo thời gian, không giảm số retry.
- **Circuit breaker** là thứ cắt tải: sau 5 lỗi liên tiếp `allow()` trả False, request không chạm `main-large` nữa, `amplification` ở `outage` 3,0 → 0,304. Nhưng một mình breaker chỉ biến lỗi chậm thành lỗi nhanh (`breaker_open`).
- **Fallback** biến lỗi nhanh đó thành thành công: `outage` 0,0 → 1,0, `fallback_share` = 1,0. Trong `results/chaos-outage.requests.jsonl` có 62 request `attempts = 1` (đi thẳng sang `fallback-small` khi breaker mở) và 7 request `attempts = 4` (3 lần ở `main-large` + 1 lần fallback): 2 request đầu tiên trước khi breaker mở, còn lại là các probe half-open mỗi 2 s. Đó là toàn bộ 0,304 lần gọi thừa mỗi request.
- `errors` có `fallback_share` = 0 và mọi request đều phục vụ bởi `main-large`: với 20% lỗi ngẫu nhiên hiếm khi có 5 lỗi liên tiếp nên breaker không mở oan; phân bố `attempts` là 54 × 1, 10 × 2, 5 × 3 lần.

Ngưỡng CP2: `errors.success_rate` = 1,0 ≥ 0,97, `outage.success_rate` = 1,0 ≥ 0,95, `amplification` 1,29 và 1,304 ≤ 1,6.

**B2.** Status được retry và lý do.

Tôi retry **502, 503, 504**: đó là lỗi tạm thời phía server (stream đứt, quá tải hoặc model sập, hết thời gian). Gửi lại đúng request đó vài trăm ms sau có xác suất thành công độc lập với lần trước, như dòng `errors` cho thấy. Request chat chỉ đọc, không có tác dụng phụ ngoài chi phí token, nên retry an toàn về idempotency.

Tôi không retry các 4xx khác vì chúng là lỗi xác định: 400 (body sai, `unknown model`) hay 401/403 (key sai) retry 3 lần thì cả 3 lần đều hỏng. Hại: (1) nhân tải provider ×3 mà không cứu được request nào, giống dòng `b1` ở `outage` (amplification 3,0, success 0); (2) cộng thêm backoff vào thời gian chờ trước khi trả cùng một lỗi; (3) với 401, gọi dồn bằng key sai có thể làm provider khoá key, kéo theo tenant hợp lệ; (4) breaker đếm các lỗi đó là "model hỏng" và mở oan, đẩy mọi tenant sang fallback. 429 là trường hợp riêng, xem B3.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`.

Ở kịch bản này ITPM bị cắt còn 15 000 token/phút/key. Mỗi request có 72 input token (`gen_ai.usage.input_tokens` trong `results/chaos-ratelimit.spans.jsonl`), nên key chỉ chịu được ~250 token/s ÷ 72 ≈ 3,5 req/s trong khi `shop` gửi 8 req/s. `retry-after` provider trả luôn ≥ 1 s (`max(1, round(wait))`).

| Lựa chọn | success | good_rate | p95 TTFT | amplification |
|---|---:|---:|---:|---:|
| Chờ đúng `retry-after` rồi retry (`steps/b4-fallback`) | 0,9259 | 0,8025 | 2172 ms | 1,444 |
| Không retry 429, trả lỗi ngay (`steps/b5-no-retry-429`) | 0,8519 | 0,8519 | 172 ms | 1,074 |

Chờ `retry-after` cứu thêm ~7 điểm `success_rate`, nhưng mọi request được cứu đều có TTFT ≥ 1 s, tức vẫn trượt SLO độ trễ. p95 TTFT lên 2172 ms và `good_rate` (thành công **và** ≤ 800 ms) còn **giảm** từ 0,8519 xuống 0,8025: request retry quay lại tiêu token của bucket ITPM, nên request mới đến sau cũng gặp 429 và cũng phải chờ. Retry sớm hơn `retry-after` thì vô ích vì bucket chưa nạp lại.

Tôi chọn **không retry 429 ở gateway**: với agent CSKH tương tác, trả lỗi nhanh để client báo "thử lại sau" tốt hơn để khách nhìn màn hình trống 2 s, và gateway không đốt thêm quota. Fallback cũng không cứu được vì ITPM tính theo key chứ không theo model: 6 request có `reason = breaker_open` trong `results/chaos-ratelimit.requests.jsonl`, tức breaker `main-large` mở vì 429 bị đếm là lỗi, sang `fallback-small` vẫn 429. Sửa đúng cho 429 nằm ngoài retry: nâng ITPM hoặc tách key theo tenant, rút gọn prompt, và đặt bucket gateway theo **input token** thấp hơn quota provider (C3). Hạn chế đã biết: gateway khoá không chuyển `retry-after` cho client, và breaker coi 429 là lỗi model.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`.

Capacity: `main-large` có 6 decode slot; mỗi request giữ slot trong TTFT gốc ~0,12 s + 31 token × 8 ms ≈ 0,37 s (baseline đo `total_ms` p50 = 375 ms trong `results/baseline.requests.jsonl`). Theo Little, thông lượng tối đa ≈ 6 / 0,375 ≈ **16 req/s**, khớp `capacity is ~15 req/s` của lab.

Tôi chọn bucket không phải để chia đều capacity mà để **không tenant nào một mình chiếm được capacity**, đồng thời không bao giờ chặn tải bình thường của tenant hợp lệ. Phần quá tải tổng (nhiều tenant cùng hợp lệ) để cho shedding (C2) xử lý. Quá trình chọn có số đo:

| Cấu hình | `baseline` success | `fairness` shop good | Ghi chú |
|---|---:|---:|---|
| 8 req/s, burst 8, chưa shedding (`steps/c1-bucket`) | **0,8759** (17 × 429 `tenant_rate_limit`) | 1,0 | quota thấp hơn đỉnh Poisson của shop: tự gây lỗi cho tenant hợp lệ, trượt SLO |
| 10 req/s, burst 20, có shedding (`steps/c4-bucket10`) | 1,0 | 0,9722 | request shop bị shed là request thứ 16 trong log, lúc noisy vừa xả burst |
| 10 req/s, burst 10 (`steps/c5-burst10`) | 0,9927 (1 × 429) | 1,0 | burst quá nhỏ, baseline lại mất 1 request |
| **10 req/s, burst 15** (`steps/c6-burst15`, bản nộp) | **1,0** | 0,9722; bản nộp `results/fairness.json` = **0,9444** | dao động 1 request giữa các lần chạy (36 request shop) |

- `tenant_rate_per_s = 10`: cao hơn tải bình thường của shop (baseline 8 req/s Poisson, thực tế 137 request/15 s ≈ 9,1 req/s) để không 429 oan, nhưng chỉ bằng ~60% capacity, nên `noisy` 30 req/s không thể lấy hết slot: noisy bị chặn 191 lần `tenant_rate_limit`.
- `tenant_burst = 15` ≈ 1,5 s quota: đủ hấp thụ cụm Poisson của tenant bình thường, nhưng giới hạn cú xả ban đầu của tenant ồn (15 request ≈ 1 lần đầy `max_inflight` = 14). Request `shop` bị shed trong lab đều rơi vào vài giây đầu, khi `noisy` đang tiêu burst.

**C2.** 503 sớm so với xếp hàng (`results/before/fairness.json` so với `results/fairness.json`).

| | shop good_rate | shop p95 TTFT | noisy good_rate | request tốt (≤ 800 ms) / 341 | request 200 nhưng trễ > 800 ms |
|---|---:|---:|---:|---:|---:|
| starter | 0,0833 | 9797 ms | 0,0656 | 23 | 290 |
| bản nộp | **0,9444** | **578 ms** | 0,3475 | **140** | **0** |

Với starter, provider vẫn bận suốt (313 request trả 200) nhưng 290 trong số đó trả về sau 800 ms, nhiều cái sau 9 s. Đó là công vô ích: slot decode bị chiếm để phục vụ câu trả lời mà khách đã bỏ đi, trong khi request của `shop` phải xếp sau hàng đợi của `noisy`. Xếp hàng không tạo thêm capacity, chỉ cộng thời gian chờ vào **mọi** request (Little: L tăng, λ ra không đổi ⇒ W tăng).

Từ chối sớm làm ngược lại: 201 request bị từ chối (191 × 429 ở bucket, 10 × 503 shed) với `total_ms` = 0, tức dưới độ phân giải đồng hồ ~16 ms (`results/fairness.requests.jsonl`), nên client biết ngay để thử lại sau hoặc hạ cấp, còn slot chỉ phục vụ request còn kịp SLO. Kết quả là số câu trả lời tốt tăng từ 23 lên 140 (×6) với **cùng capacity**, `shop` từ 0,0833 lên 0,9444, và ngay cả `noisy` cũng tốt hơn (0,0656 → 0,3475) vì phần được nhận thì được phục vụ đúng hạn. Shedding cũng là thứ giữ goodput qua đầu gối ở Phần D: chỉ có bucket (`steps/c1-bucket/ramp.csv`) thì goodput ở 28 req/s vẫn sụp còn 3,0 req/s vì ba tenant hợp lệ cộng lại vượt capacity.

`should_shed` dùng hai tín hiệu: `inflight ≥ max_inflight` (14 = 6 slot đang decode + 8 chờ ≈ 0,5 s hàng đợi), và khi p95 TTFT gần đây > 650 ms thì siết còn 8 in-flight. Tín hiệu độ trễ phải đi kèm `inflight`: nếu shed chỉ theo độ trễ thì không request nào hoàn thành, `recent_p95_ttft_ms` không bao giờ được làm mới và gateway sẽ từ chối mãi mãi.

**C3.** Token bucket khi có nhiều replica và bản production.

Bucket hiện nằm trong bộ nhớ từng process. Với 3 replica sau load balancer, mỗi replica có bucket riêng nên quota thực của một tenant là **3 × 10 = 30 req/s, burst 45**: đúng bằng tốc độ `noisy` trong lab, tức là giới hạn mất tác dụng. Ngược lại, nếu chia quota cho 3 (3,3 req/s mỗi replica) thì tenant hợp lệ có thể bị 429 oan khi LB phân phối lệch hoặc khi một replica chết và tải dồn về hai replica còn lại. Thêm/bớt replica khi autoscale cũng làm quota thay đổi ngầm.

Bản production cần:

1. **Bucket dùng chung trên Redis, cập nhật nguyên tử bằng script Lua** (`EVALSHA`): đọc–nạp–trừ `tokens`/`ts` của hash theo tenant trong một lệnh, có TTL. Nếu đọc rồi ghi bằng hai lệnh, hai replica cùng đọc 1 token và cùng tiêu nó (race y như khi bỏ `lock` trong `TokenBucket.allow`). Lấy giờ bằng `TIME` của Redis để tránh lệch đồng hồ giữa máy.
2. **Giới hạn theo token, không chỉ theo request**: provider tính quota bằng input/output token mỗi phút, nên request 8 000 token và request 72 token không thể tính như nhau. Gateway trừ trước input token ước lượng + `max_tokens`, hoàn lại phần output không dùng khi stream kết thúc, và đặt quota thấp hơn quota provider để chặn trước khi provider trả 429 (B3).
3. **Khi Redis lỗi**: fail-open có giới hạn (về bucket cục bộ với quota / số replica), kèm metric và cảnh báo; trả `retry-after` cho client.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered (`results/before/ramp.csv` so với `results/ramp.csv`; mỗi bậc 6 s, tải Poisson chia đều `shop`/`bank`/`batch`).

| offered (req/s) | starter goodput | starter p95 TTFT | starter good_rate | bản nộp goodput | bản nộp p95 TTFT | bản nộp good_rate |
|---:|---:|---:|---:|---:|---:|---:|
| 4 | 3,5 | 156 | 1,0 | 3,5 | 157 | 1,0 |
| 8 | 6,33 | 188 | 1,0 | 6,33 | 172 | 1,0 |
| 12 | 11,83 | 375 | 1,0 | 11,83 | 375 | 1,0 |
| 16 | **17,5** | 688 | 1,0 | **17,33** | 531 | 0,9905 |
| 20 | 8,5 | 1390 | 0,4397 | 16,83 | 625 | 0,8707 |
| 24 | 9,17 | 2922 | 0,3793 | 16,5 | 687 | 0,6828 |
| 28 | **3,17** | 4984 | 0,1073 | **17,5** | 641 | 0,5932 |

```
goodput (req/s)      starter: #   bản nộp: =
 4  ####                 ====
 8  ######               ======
12  ############         ============
16  ##################   =================
20  ########             =================
24  #########            =================
28  ###                  ==================
```

- **Starter**: đầu gối nằm giữa 16 và 20 req/s (`first_step_below_slo_rps` = 20, `max_goodput_rps` = 17,5). Qua đầu gối, goodput **sụp** chứ không đi ngang: 17,5 → 8,5 → 3,17 req/s, dù `success_rate` vẫn 1,0 ở mọi bậc. Provider vẫn trả lời hết, chỉ là trả muộn: hàng đợi trước 6 slot dài dần nên p95 TTFT tăng 688 → 4984 ms và mọi request đều trượt 800 ms. Đây là goodput collapse kinh điển của tải open-loop: client không chậm lại khi server chậm.
- **Bản nộp**: đầu gối vẫn ở cùng chỗ (`first_step_below_slo_rps` = 20, `max_goodput_rps` = 17,5) vì capacity là của provider, policy không tạo thêm slot. Khác biệt là **sau đầu gối goodput đi ngang ở 16,5–17,5 req/s** thay vì sụp, và p95 TTFT không vượt 687 ms: phần tải vượt capacity bị shed bằng 503 tức thì, phần được nhận vẫn trong SLO. Ở 28 req/s goodput = 17,5 = 100% `max_goodput_rps` (ngưỡng CP4 là ≥ 80%).
- Chọn `max_inflight` là đánh đổi quanh đầu gối: cap 12 (`steps/c2-shed/ramp.csv`) cho p95 ~500 ms khi quá tải nhưng shed ~3% ngay ở 16 req/s (good_rate 0,9714, đầu gối tụt về 16); cap 16 (`steps/c3-inflight16/ramp.csv`) giữ hàng đợi dài hơn, p95 sát 650 ms nên chốt chặn độ trễ bật/tắt liên tục, goodput ở 16 req/s còn 15,83. Cap 14 (`steps/d1-inflight14`, bản nộp) giữ bậc 16 ≥ 0,99 mà p95 khi quá tải vẫn dưới 800 ms. (Hai lần thử c2/c3 chạy khi bucket còn 8 req/s; ở bậc 16 mỗi tenant chỉ ~5,3 req/s nên bucket không tác động, so sánh ở bậc này là công bằng.)

**D2.** Kiểm Little's law.

Thời gian phục vụ một request khi không xếp hàng lấy từ `results/baseline.requests.jsonl` (137 request, 8 req/s, slot rảnh): `total_ms` trung bình **W = 382,6 ms** (TTFT trung bình 127,8 ms + 31 × TPOT 8,22 ms). Mỗi slot giữ suốt thời gian đó, nên:

- Thông lượng tối đa lý thuyết = S / W = 6 / 0,3826 s ≈ **15,7 req/s**.
- Đo được: `max_goodput_rps` = 17,5 (bậc 16 của starter và bậc 28 của bản nộp). Lệch ~11% vì `goodput_rps` = số request tốt đến **trong** cửa sổ 6 s chia cho 6, còn request đến cuối bậc vẫn được phục vụ trong vài trăm ms sau đó (hàng đợi ngắn được xả sau cửa sổ). Ngoài ra bậc "16" thực ra có 105 request/6 s = 17,5 req/s do Poisson. Tính lại: 6 s × 15,7 = 94 request + phần xả của ~8 request đang chờ ≈ 102–105, khớp 104 request 200 ở bậc 16 trong `results/ramp.csv`.
- Kiểm `L = λ·W` trên `fairness` (có log từng request): bản nộp phục vụ 140 request trong 10 s, λ ≈ 14 req/s, W trung bình = 0,449 s ⇒ **L ≈ 6,3**: gần đúng 6 slot đều bận và hầu như không có hàng đợi, đúng như thiết kế `max_inflight`. Starter phục vụ 313 request với W trung bình 5,9 s; vì thông lượng bị chặn ở ~15,7 req/s nên L ≈ 15,7 × 5,9 ≈ 93 request trong hệ thống, tức ~87 request xếp hàng. Thời gian chờ dự đoán 87 / 15,7 ≈ 5,5 s khớp TTFT trung bình đo được 5,64 s (`results/before/fairness.requests.jsonl`).
- Hệ quả cho cấu hình: để TTFT ≤ 800 ms thì thời gian chờ ≤ ~0,65 s ⇒ hàng đợi ≤ 0,65 × 15,7 ≈ 10 request; tôi lấy 8 chờ + 6 đang decode = `max_inflight` 14 để chừa phần đuôi cho p95.

**D3.** Số replica cho 60 req/s.

Giả định: request giống lab (72 input token, 32 output token, W ≈ 0,38 s), tải Poisson, một "replica provider" = một pool `main-large` 6 slot như mock, policy giống bản nộp.

1. **Điểm vận hành mỗi replica provider**: không chạy sát 15,7 req/s vì ở đó p95 đã 531–688 ms và chỉ cần dao động là trượt. Ở 12 req/s (`results/ramp.csv`) p95 = 375 ms, good_rate 1,0, tương đương độ sử dụng ρ ≈ 12 / 15,7 ≈ 0,77. Lấy **12 req/s/replica**.
2. 60 / 12 = **5 replica provider**, cộng 1 dự phòng (N+1: một replica chết hoặc đang deploy thì 5 còn lại vẫn ở ρ = 0,77) ⇒ **6 replica `main-large`** (36 slot). Kiểm: với 5 replica còn sống, λ mỗi replica = 12 req/s; với 6 replica, 10 req/s (p95 ~375 ms hoặc thấp hơn).
3. **Fallback**: `fallback-small` 12 slot, W ≈ 0,05 + 31 × 0,004 ≈ 0,17 s ⇒ ~69 req/s/replica theo Little. Hai replica fallback (N+1) đủ gánh toàn bộ 60 req/s khi `main-large` sập như kịch bản `outage`.
4. **Gateway**: gateway chỉ làm I/O, nên số replica do khả dụng quyết định chứ không do CPU. Tổng request đồng thời L = 60 × 0,45 ≈ 27; giữ **3 replica gateway**, giả định mỗi replica chịu ≥ 30 req/s (trong lab một gateway nhận 28 req/s ở bậc cuối ramp mà không phải điểm nghẽn), chết 1 vẫn còn 2 × 30 = 60. Khi đó `max_inflight` mỗi gateway phải tính lại theo pool chung: 6 replica × 14 / 3 gateway ≈ 28, và token bucket phải chuyển sang Redis (C3).
5. **Quota provider**: ITPM 60 000 token/phút/key = 1 000 token/s ÷ 72 ≈ 13,9 req/s mỗi key. 60 req/s dồn vào ít key sẽ bị 429 như kịch bản `ratelimit`, nên cần nâng quota hoặc chia key theo tenant (≥ 5 key cho 60 req/s).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`, kết quả `results/alerts.json`).

Burn rate b = tỉ lệ lỗi trong cửa sổ / budget (1%). Một cửa sổ dài W phút ở burn b tiêu `b × W / 43 200` budget 30 ngày.

| Rule | Severity | Cửa sổ dài / ngắn | Ngưỡng | Budget tiêu trong cửa sổ dài | Hết budget sau | Bắt được |
|---|---|---|---:|---:|---|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | 14,4 × 60 / 43 200 = **2%** | 50 giờ | `fast_burn` sau **34 phút** |
| `page-slow` | page | 360 / 30 phút | 6 | 6 × 360 / 43 200 = **5%** | 5 ngày | `slow_burn` sau **273 phút** |
| `ticket-chronic` | ticket | 4 320 / 360 phút | 1 | 1 × 4 320 / 43 200 = **10%** | 30 ngày (đúng bằng cửa sổ SLO) | `chronic` sau **2 200 phút**, không page |

`summary`: `fast_burn_paged`, `slow_burn_paged`, `chronic_ticketed` đều `true`; `chronic_paged` và `blip_paged` đều `false`; `noise_pages` = 0; `noise` của cả 3 rule = 0.

Lý do chọn và kiểm bằng cơ chế:

- **Page khi đáng đánh thức người**: tiêu 2% budget trong 1 giờ (hay 5% trong 6 giờ) nghĩa là nếu không ai làm gì thì hết budget tháng trong 2–5 ngày. 10% trong 3 ngày thì còn ~27 ngày, xử lý trong giờ làm việc là đủ, nên là ticket.
- **Độ trễ phát hiện khớp lý thuyết**: với sự cố burn b không đổi, cửa sổ dài vượt ngưỡng sau m = W × ngưỡng / b phút. `fast_burn` (25% lỗi, b ≈ 25): 60 × 14,4 / 25 ≈ 35 phút, đo được 34. `slow_burn` (b = 8): 360 × 6 / 8 = 270, đo 273 (đêm ít traffic nên nhiễu hơn). `chronic` (b = 2): 4 320 × 1 / 2 = 2 160, đo 2 200.
- **Không page vì nhiễu**: `blip` (30% lỗi trong 3 phút, tiêu 0,29% budget theo `budget_consumed`) làm cửa sổ 5 phút vượt 14,4 nhưng cửa sổ 60 phút chỉ đạt ~30 × 3 / 60 ≈ 1,5, nên luật multiwindow không bắn. Spike 1 phút 5% (b = 5) không vượt ngưỡng nào. Luật starter (`error-rate-5m`, một cửa sổ 5 phút, burn 1) page mọi sự cố ngay phút 0 nhưng cũng page `blip`, page `chronic` (lẽ ra chỉ ticket) và 5 lần nhiễu (`results/before/alerts.json`: `blip_paged: true`, `chronic_paged: true`, `noise_pages: 5`). Nhanh nhưng làm on-call mất niềm tin vào page.
- **Cửa sổ ngắn = 1/12 cửa sổ dài** để tắt nhanh: sau khi `fast_burn` dừng lúc phút 60, cửa sổ 60 phút còn trên 14,4 thêm ~25 phút nữa, nhưng cửa sổ 5 phút rơi xuống dưới ngưỡng sau ≤ 5 phút, nên cảnh báo tự resolve gần đúng lúc hết sự cố.
- **Đánh đổi đã đo**: thêm luật 15 / 2 phút ở cùng ngưỡng 14,4 (tức page khi tiêu 0,5% budget) rút thời gian page `fast_burn` từ 34 xuống **8 phút**, vẫn `blip_paged: false`, `noise_pages: 0` (`results/steps/e1-fast15/alerts.json`). Tôi chưa đưa vào bản nộp vì nó nhạy hơn bộ chuẩn của Workbook (một blip 30% kéo dài ≥ 8 phút sẽ page) và mới kiểm trên một timeline; đây là action item trong postmortem E3.

**E2.** Runbook: cảnh báo `page-fast` (burn > 14,4 ở cả 60 phút và 5 phút).

*Ý nghĩa*: đang tiêu ≥ 2% error budget 30 ngày mỗi giờ; giữ nguyên thì hết budget trong ≤ 50 giờ. Mục tiêu: giảm burn dưới 14,4 trong 30 phút kể từ page.

1. **Xác nhận (≤ 5 phút)**: ack page. Mở dashboard SLO: tỉ lệ lỗi 5 phút / 60 phút, burn rate, p95 TTFT, request/s theo tenant. Kiểm tra cảnh báo có thật: số request trong cửa sổ đủ lớn (không phải 3/5 request ban đêm), các replica gateway đều `GET /readyz` = 200 (replica đang drain mà vẫn nhận traffic thì là lỗi LB, không phải provider).
2. **Khoanh vùng bằng log JSON** (`*.requests.jsonl`, một dòng mỗi request) trong 15 phút gần nhất, đếm theo `status` + `reason`:
   - `reason = provider_503 / provider_502 / provider_504` → provider hoặc model lỗi. Xem `model`, `attempts` (= `max_attempts` nghĩa là retry đã hết), `fallback`.
   - `reason = breaker_open` → breaker đã mở; xem fallback có đỡ không (`fallback = true`, status 200).
   - `reason = provider_429` → hết quota ITPM của key; xem `input_tokens` và tenant nào tăng.
   - `reason = shed` hoặc p95 `ttft_ms` cao → quá tải capacity (Phần D). `reason = tenant_rate_limit` dồn vào một tenant → noisy neighbour.
   - Theo `tenant` để biết ai bị ảnh hưởng; lấy vài `correlation_id` lỗi để tra span (`http.response.status_code`, `gen_ai.request.model` so với `gen_ai.response.model`, `app.attempts`).
3. **Giảm thiểu, theo thứ tự rủi ro thấp đến cao** (mỗi bước chờ 5 phút xem cửa sổ 5 phút có xuống không):
   1. Provider/model lỗi mà `fallback_share` ≈ 0: bật hoặc ép fallback (`fallback_model = fallback-small`; nếu `main-large` lỗi lẻ tẻ nên breaker không mở, tạm đặt `primary_model = fallback-small`). Chấp nhận chất lượng thấp hơn, ghi lại thời điểm degrade.
   2. Quá tải do một tenant: siết `tenant_rate_per_s`/`tenant_burst` của tenant đó (hoặc tạm khoá `batch`), giữ quota tenant tương tác (`shop`, `bank`).
   3. Quá tải chung: scale thêm replica provider/gateway theo D3; giữ shedding bật, không nới `max_inflight` (nới chỉ đổi 503 nhanh thành timeout chậm).
   4. 429 từ provider: không tăng retry; liên hệ provider nâng quota, chuyển tenant lớn sang key riêng.
   5. Vừa deploy gateway/policy trước khi bắt đầu lỗi: rollback trước, điều tra sau.
4. **Escalate** cho incident commander và kênh hỗ trợ provider nếu: sau 30 phút từ page burn vẫn > 14,4; hoặc budget tháng đã tiêu > 5%; hoặc burn > 50 (lỗi > 50%); hoặc fallback cũng lỗi. Thông báo trạng thái cho chủ tenant bị ảnh hưởng mỗi 30 phút.
5. **Đóng**: cảnh báo tự resolve (cửa sổ 5 phút < 14,4) **và** tỉ lệ lỗi 30 phút gần nhất về mức nền (~0,1%) **và** đã gỡ các biện pháp tạm (trả `primary_model`, quota tenant) mà burn không tăng lại. Ghi lại budget đã tiêu; tiêu > 2% budget thì phải viết postmortem.

**E3.** Postmortem không đổ lỗi: sự cố `fast_burn`.

*Postmortem: tỉ lệ lỗi 25% trên agent CSKH, ngày 6 của cửa sổ SLO (10:00–11:00, dữ liệu mô phỏng `lab.py burn`).*

**Tóm tắt.** Trong 60 phút, 25% request `/chat` của cả ba tenant trả lỗi 503. Cảnh báo `page-fast` bắn sau 34 phút. Lỗi dừng lúc 11:00 khi provider khôi phục, đúng lúc biện pháp fallback đang được áp dụng.

**Tác động.** Tiêu **4,66%** error budget 30 ngày (`budget_consumed` = 0,0466 trong `results/alerts.json`), khoảng ¼ số câu trả lời trong giờ cao điểm (~300 req/phút) bị lỗi. Riêng 34 phút trước khi page đã tiêu ước ~2,6% (34/60 × 4,66%). Không mất dữ liệu; khách có thể gửi lại câu hỏi.

**Timeline** (phút tính từ lúc bắt đầu; thời điểm bắt đầu, độ dài, lúc page và budget lấy từ `results/alerts.json`, các mốc phản ứng sau phút 34 là diễn tập theo runbook E2):
- 00: provider bắt đầu trả 503 cho ~25% request tới `main-large`.
- 00–34: retry của gateway không cứu được (xem nguyên nhân); breaker không mở; burn ≈ 25 nhưng cửa sổ 60 phút chưa đạt 14,4.
- 34: `page-fast` bắn. 38: on-call ack, theo runbook bước 2 thấy `reason = provider_503`, `attempts = 3`, `fallback = false`.
- 50: quyết định ép `primary_model = fallback-small` (runbook bước 3.1). 58: thay đổi bắt đầu rollout.
- 60: provider khôi phục, tỉ lệ lỗi về nền. 65: cửa sổ 5 phút xuống dưới ngưỡng, cảnh báo resolve. 90: trả cấu hình, đóng sự cố.

**Nguyên nhân gốc (giả định).** Một shard của `main-large` phía provider lỗi sau khi provider deploy và nhận ~25% traffic theo hash phiên. Hai cơ chế của gateway không phản ứng: (1) retry rơi vào cùng shard nên 3 lần thử đều 503, tức chỉ tăng tải (~×1,5) mà không tăng success; (2) breaker mở theo **5 lỗi liên tiếp**, nhưng với 25% lỗi xen kẽ thì xác suất 5 lỗi liền nhau chỉ ~0,1%, nên breaker không bao giờ mở và fallback không được dùng. Hệ thống làm đúng như cấu hình; cấu hình chưa tính tới lỗi một phần có tương quan.

**Điều làm tốt.** Multiwindow alert page đúng sự cố và không page nhầm (`noise_pages` = 0); log JSON có `reason`/`attempts`/`fallback` giúp khoanh vùng trong 4 phút; shedding và bucket giữ p95 TTFT của request thành công trong SLO.

**Điều cần cải thiện.** 34 phút từ lúc bắt đầu đến khi page quá lâu so với sự cố 60 phút; ép fallback mất 20 phút vì là thao tác cấu hình tay; breaker không nhạy với lỗi một phần.

**Action item.**

| Việc | Chủ sở hữu | Hạn |
|---|---|---|
| Thêm luật page 15 / 2 phút ×14,4 sau khi kiểm thêm trên dữ liệu thật (thử nghiệm: page sau 8 phút, 0 nhiễu, `results/steps/e1-fast15/alerts.json`) | SRE on-call lead | 2 tuần |
| Breaker theo tỉ lệ lỗi trong cửa sổ trượt (ví dụ > 20% trên ≥ 20 request) thay cho N lỗi liên tiếp | Nhóm gateway | 1 sprint |
| Lần retry cuối chuyển sang fallback model thay vì thử lại cùng model | Nhóm gateway | 1 sprint |
| Công tắc "ép fallback" một lệnh, có trong runbook bước 3.1 | Nhóm platform | 1 tuần |
| Game day mỗi quý với kịch bản lỗi 25% có tương quan | SRE lead | quý tới |

## Ghi chú dùng AI

Dùng Claude Code (Anthropic) để tra cứu khái niệm (multiwindow burn rate, full jitter), gợi ý script đọc log JSON và góp ý câu chữ. Số liệu được đối chiếu lại với `results/` sau khi chạy `lab.py`; các phép tính ở A2, D2, E1 được tự kiểm tra lại. Không đưa key hay dữ liệu thật vào prompt.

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

Từ chối sớm làm ngược lại: 201 request bị từ chối (191 × 429 ở bucket, 10 × 503 shed) với `total_ms` = 0 (đo được trong `results/fairness.requests.jsonl`), nên client biết ngay để retry sau hoặc hạ cấp, còn slot chỉ phục vụ request còn kịp SLO. Kết quả là số câu trả lời tốt tăng từ 23 lên 140 (×6) với **cùng capacity**, `shop` từ 0,0833 lên 0,9444, và ngay cả `noisy` cũng tốt hơn (0,0656 → 0,3475) vì phần được nhận thì được phục vụ đúng hạn. Shedding cũng là thứ giữ goodput qua đầu gối ở Phần D: chỉ có bucket (`steps/c1-bucket/ramp.csv`) thì goodput ở 28 req/s vẫn sụp còn 3,0 req/s vì ba tenant hợp lệ cộng lại vượt capacity.

`should_shed` dùng hai tín hiệu: `inflight ≥ max_inflight` (14 = 6 slot đang decode + 8 chờ ≈ 0,5 s hàng đợi), và khi p95 TTFT gần đây > 650 ms thì siết còn 8 in-flight. Tín hiệu độ trễ phải đi kèm `inflight`: nếu shed chỉ theo độ trễ thì không request nào hoàn thành, `recent_p95_ttft_ms` không bao giờ được làm mới và gateway sẽ từ chối mãi mãi.

**C3.** Token bucket khi có nhiều replica và bản production.

Bucket hiện nằm trong bộ nhớ từng process. Với 3 replica sau load balancer, mỗi replica có bucket riêng nên quota thực của một tenant là **3 × 10 = 30 req/s, burst 45**: đúng bằng tốc độ `noisy` trong lab, tức là giới hạn mất tác dụng. Ngược lại, nếu chia quota cho 3 (3,3 req/s mỗi replica) thì tenant hợp lệ có thể bị 429 oan khi LB phân phối lệch hoặc khi một replica chết và tải dồn về hai replica còn lại. Thêm/bớt replica khi autoscale cũng làm quota thay đổi ngầm.

Bản production cần:

1. **Trạng thái bucket dùng chung** (Redis) và thao tác đọc–nạp–trừ **nguyên tử** bằng một script Lua (`EVALSHA`), lưu `tokens` và `ts` trong một hash theo `tenant`, có TTL. Nếu đọc rồi ghi bằng hai lệnh riêng, hai replica cùng đọc 1 token và cùng tiêu nó (race y như khi bỏ `lock` trong `TokenBucket.allow`). Dùng giờ của Redis (`TIME`) thay cho giờ từng máy để tránh lệch đồng hồ.
2. **Giới hạn theo token chứ không chỉ theo request**: provider tính quota bằng input/output token mỗi phút (ITPM/OTPM), nên một request 8 000 token và một request 72 token không thể tính như nhau. Gateway nên trừ trước số input token ước lượng (đếm từ prompt) và `max_tokens`, rồi hoàn lại phần output không dùng khi stream kết thúc. Đặt quota gateway thấp hơn quota provider để từ chối trước khi provider trả 429 (liên quan B3).
3. **Chính sách khi Redis lỗi**: fail-open có giới hạn (fallback về bucket cục bộ với quota/số replica) thay vì chặn toàn bộ, kèm metric và cảnh báo.
4. Quota theo hợp đồng từng tenant (tier), trả `retry-after` và header `x-ratelimit-remaining` cho client, và tách hàng ưu tiên (tenant tương tác như `shop` trước `batch`).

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
4. **Gateway**: gateway chỉ làm I/O, nên số replica do khả dụng quyết định chứ không do CPU. Tổng request đồng thời L = 60 × 0,45 ≈ 27; giữ **3 replica gateway** (mỗi replica đủ 30 req/s, chết 1 vẫn còn 2 × 30 = 60). Khi đó `max_inflight` mỗi gateway phải tính lại theo pool chung: 6 replica × 14 / 3 gateway ≈ 28, và token bucket phải chuyển sang Redis (C3).
5. **Quota provider**: ITPM 60 000 token/phút/key = 1 000 token/s ÷ 72 ≈ 13,9 req/s mỗi key. 60 req/s dồn vào ít key sẽ bị 429 như kịch bản `ratelimit`, nên cần nâng quota hoặc chia key theo tenant (≥ 5 key cho 60 req/s).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule: _(điền)_

**E2.** Runbook cảnh báo page nhanh: _(điền)_

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang): _(điền)_

## Ghi chú dùng AI

_(điền)_

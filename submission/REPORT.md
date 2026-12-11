# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Hoàng · MSSV: 2A202603447 · Máy đo: AMD Ryzen 5 7500F (6 lõi / 12 luồng), Windows 11 Pro 10.0.26200, Python 3.11.9

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. Số "trước" lấy từ `results/before/` (policy khởi đầu).

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT.

| SLI | Sự kiện tốt / tổng sự kiện | SLO |
|---|---|---|
| Khả dụng | request `/chat` có `status == 200` / mọi request có key hợp lệ, đo tại gateway | 99% / 30 ngày |
| TTFT | request thành công có `ttft_ms ≤ 800` / request thành công (tính từ lúc gateway nhận, gồm xếp hàng, retry, backoff) | p95 ≤ 800 ms |
| TPOT | `tpot_ms` p95, chỉ theo dõi | không page |

TTFT và TPOT do hai cơ chế khác nhau quyết định. TTFT phụ thuộc hàng đợi decode slot, retry và prefill, nên gateway điều khiển được (shedding, bucket, fallback). TPOT là tốc độ sinh token của model (`main-large` ≈ 8 ms/token). Khi quá tải ở `results/before/fairness.json`, TTFT p50 của `shop` tăng từ 125 lên 6 750 ms nhưng TPOT p50 chỉ đổi 8,06 → 8,55 ms. Gộp thành `total_ms` thì độ dài câu trả lời chi phối (p50 375 ms so với TTFT p50 125 ms ở `results/baseline.json`) và che tín hiệu quá tải.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`.

Đọc `results/baseline.requests.jsonl` (137 dòng, cả 137 `status == 200`), lấy nearest-rank giống `pct` của gateway:

```python
rs = [json.loads(l) for l in open("results/baseline.requests.jsonl", encoding="utf-8")]
t = sorted(r["ttft_ms"] for r in rs if r["status"] == 200)
p95 = t[min(len(t) - 1, int(0.95 * len(t)))]
```

| Số | Tự tính | `baseline.json` |
|---|---:|---:|
| TTFT p50 / p95 / p99 | 125,0 / 172,0 / 218,0 ms | 125,0 / 172,0 / 218,0 ms |
| TPOT p50 / p95 | 8,06 / 8,58 ms | 8,06 / 8,58 ms |

Khớp hoàn toàn. Lệch chỉ xảy ra nếu tính cả request lỗi (TTFT `null`), dùng nội suy, hoặc dùng trung bình (129,2 ms, che đuôi). `ttft_ms` trên Windows là bội của ~15,6 ms do độ phân giải `time.monotonic()`. Baseline đạt SLO: `meets_slo = true`, `success_rate = 1.0`.

**A3.** Error budget 30 ngày.

- Theo thời gian: (1 − 0,99) × 43 200 phút = **432 phút** (7,2 giờ).
- Theo request ở 300 req/phút: 1% × 12 960 000 = **129 600 request lỗi**, tức ~4 320/ngày hay 3/phút nếu tiêu đều.
- Sự cố 100% lỗi hết budget sau 432 phút; sự cố 25% lỗi (burn 25×) hết sau ~29 giờ.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook. Mỗi dòng cộng dồn lên dòng trên (`lab.py chaos --out results/steps/<bước>`); ô là `success_rate / p95 TTFT (ms) / amplification`.

| Thay đổi | errors | outage | ratelimit |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 157 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 172 / 1,0 |
| + retry {429, 502–504} ×3, không chờ (`steps/b1-retry-no-backoff`) | 0,9855 / 156 / 1,275 | 0,0 / – / **3,0** | 0,8519 / 203 / 1,296 |
| + backoff full jitter 50–250 ms, chờ `retry-after` (`steps/b2-backoff-jitter`) | 1,0 / 235 / 1,29 | 0,0 / – / 3,0 | 0,9136 / **2156** / 1,321 |
| + breaker 5 lỗi liên tiếp, mở 2 s (`steps/b3-breaker`) | 1,0 / 250 / 1,29 | 0,0 / – / **0,304** | 0,9136 / 2156 / 1,296 |
| + fallback `fallback-small` (`steps/b4-fallback`) | 1,0 / 235 / 1,29 | **1,0** / 234 / 1,304 | 0,9259 / 2172 / 1,444 |
| + bỏ 429 khỏi retry (`steps/b5-no-retry-429`) | 1,0 / 250 / 1,29 | 1,0 / 204 / 1,304 | 0,8519 / 172 / 1,074 |
| **Bản nộp** (+ bucket, shedding; `results/chaos.json`) | **1,0 / 266 / 1,29** | **1,0 / 203 / 1,304** | **0,8519 / 157 / 1,074** |

- **Retry tức thời** cứu `errors` (3 lần cùng gặp 503 ngẫu nhiên chỉ 0,2³ = 0,8%), nhưng ở `outage` là retry storm: provider đang chết nhận gấp 3 tải, success vẫn 0.
- **Backoff + jitter** đưa `errors` lên 1,0, p95 tăng 157 → 235 ms (cap 250 ms giữ xa 800 ms). Nó chỉ giãn retry theo thời gian, không giảm khuếch đại ở `outage`.
- **Breaker** cắt tải: sau 5 lỗi liên tiếp request không chạm `main-large`, amplification 3,0 → 0,304. Một mình nó chỉ biến lỗi chậm thành lỗi nhanh.
- **Fallback** biến lỗi nhanh thành thành công: `outage` 0 → 1,0, `fallback_share` = 1,0. Trong `results/chaos-outage.requests.jsonl` có 62 request `attempts = 1` (đi thẳng fallback khi breaker mở) và 7 request `attempts = 4` (trước khi breaker mở và các probe half-open mỗi 2 s).
- Ở `errors`, `fallback_share` = 0: 20% lỗi ngẫu nhiên hiếm khi tạo 5 lỗi liền nên breaker không mở oan.

**B2.** Status được retry và lý do.

Retry **502, 503, 504**: lỗi tạm thời phía server, gửi lại sau vài trăm ms có xác suất thành công độc lập với lần trước (dòng `errors`). Request chat chỉ đọc nên retry an toàn về idempotency.

Không retry 4xx khác vì chúng xác định: 400 (body sai, model không tồn tại) hay 401/403 (key sai) thử 3 lần thì cả 3 hỏng. Retry chúng (1) nhân tải provider ×3 mà không cứu request nào, như dòng `b1` ở `outage`; (2) cộng backoff vào thời gian trả cùng một lỗi; (3) có thể làm provider khoá key; (4) khiến breaker đếm thành "model hỏng" và mở oan. 429 xem B3.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`.

ITPM bị cắt còn 15 000 token/phút/key; mỗi request 72 input token (`gen_ai.usage.input_tokens` trong `results/chaos-ratelimit.spans.jsonl`), nên key chịu ~3,5 req/s trong khi `shop` gửi 8 req/s. `retry-after` luôn ≥ 1 s.

| Lựa chọn | success | good_rate | p95 TTFT | amplification |
|---|---:|---:|---:|---:|
| Chờ `retry-after` rồi retry (`steps/b4-fallback`) | 0,9259 | 0,8025 | 2172 ms | 1,444 |
| Không retry 429 (`steps/b5-no-retry-429`) | 0,8519 | 0,8519 | 172 ms | 1,074 |

Chờ `retry-after` cứu thêm ~7 điểm success, nhưng mọi request được cứu đều có TTFT ≥ 1 s nên vẫn trượt SLO độ trễ. `good_rate` còn **giảm** 0,8519 → 0,8025 vì request retry tiêu tiếp quota ITPM, đẩy request mới cũng vào 429.

Tôi chọn **không retry 429 ở gateway**: với chat tương tác, trả lỗi nhanh để client báo "thử lại sau" tốt hơn để khách chờ 2 s, và không đốt thêm quota. Fallback cũng không cứu vì ITPM tính theo key: 6 request `reason = breaker_open` trong `results/chaos-ratelimit.requests.jsonl` sang `fallback-small` vẫn 429. Cách sửa đúng nằm ngoài retry: nâng quota hoặc tách key theo tenant, và đặt bucket gateway theo input token thấp hơn quota provider (C3).

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`.

`main-large` có 6 slot, mỗi request giữ slot ~0,375 s (`total_ms` p50 ở `results/baseline.json`), nên capacity ≈ 6 / 0,375 ≈ **16 req/s**. Bucket không chia đều capacity mà đảm bảo **không tenant nào một mình chiếm hết**, trong khi không chặn tải bình thường của tenant hợp lệ; quá tải tổng để shedding xử lý.

| Cấu hình | `baseline` success | `fairness` shop good | Ghi chú |
|---|---:|---:|---|
| 8 req/s, burst 8, chưa shed (`steps/c1-bucket`) | **0,8759** (17 × 429) | 1,0 | thấp hơn đỉnh Poisson của shop, tự gây lỗi |
| 10 req/s, burst 20 (`steps/c4-bucket10`) | 1,0 | 0,9722 | shop bị shed khi noisy xả burst |
| 10 req/s, burst 10 (`steps/c5-burst10`) | 0,9927 (1 × 429) | 1,0 | burst quá nhỏ |
| **10 req/s, burst 15** (`steps/c6-burst15`, bản nộp) | **1,0** | 0,9722; `results/fairness.json` = **0,9444** | dao động 1/36 request giữa các lần chạy |

- `tenant_rate_per_s = 10`: cao hơn tải thực của shop (137 request / 15 s ≈ 9,1 req/s) nhưng chỉ ~60% capacity, nên `noisy` 30 req/s bị chặn 191 lần `tenant_rate_limit`.
- `tenant_burst = 15` ≈ 1,5 s quota: đủ cho cụm Poisson bình thường, giới hạn cú xả đầu của tenant ồn.

**C2.** 503 sớm so với xếp hàng (`results/before/fairness.json` so với `results/fairness.json`).

| | shop good_rate | shop p95 TTFT | noisy good_rate | request tốt / 341 | 200 nhưng > 800 ms |
|---|---:|---:|---:|---:|---:|
| starter | 0,0833 | 9797 ms | 0,0656 | 23 | 290 |
| bản nộp | **0,9444** | **578 ms** | 0,3475 | **140** | **0** |

Starter vẫn trả 200 cho 313 request nhưng 290 cái quá 800 ms: slot bị chiếm để phục vụ câu trả lời khách đã bỏ, và `shop` xếp sau hàng đợi của `noisy`. Xếp hàng không tạo capacity; theo Little, L tăng khi λ ra không đổi thì W tăng cho **mọi** request.

Bản nộp từ chối 201 request (191 × 429, 10 × 503) với `total_ms` ≈ 0 (`results/fairness.requests.jsonl`): client biết ngay để thử lại hoặc hạ cấp, slot chỉ phục vụ request còn kịp SLO. Cùng capacity, số câu trả lời tốt tăng 23 → 140 (×6), cả `noisy` cũng tốt hơn. Chỉ có bucket thì chưa đủ: `steps/c1-bucket/ramp.csv` cho goodput ở 28 req/s còn 3,0 vì ba tenant hợp lệ cộng lại vượt capacity.

`should_shed` shed khi `inflight ≥ 14` (6 slot + 8 chờ ≈ 0,5 s hàng đợi), và siết còn 8 khi p95 TTFT gần đây > 650 ms. Tín hiệu độ trễ phải kèm `inflight`: shed chỉ theo độ trễ thì p95 không bao giờ được làm mới và gateway từ chối mãi.

**C3.** Token bucket khi có nhiều replica và bản production.

Bucket nằm trong bộ nhớ từng process: 3 replica sau load balancer thì quota thực là **3 × 10 = 30 req/s, burst 45**, đúng bằng tốc độ `noisy`, tức giới hạn mất tác dụng. Chia quota cho 3 thì lại 429 oan khi LB lệch hoặc một replica chết; autoscale làm quota đổi ngầm. Production cần:

1. **Bucket chung trên Redis, cập nhật nguyên tử bằng Lua** (`EVALSHA`): đọc–nạp–trừ trong một lệnh, có TTL, lấy giờ bằng `TIME` của Redis. Đọc rồi ghi bằng hai lệnh thì hai replica cùng tiêu một token.
2. **Giới hạn theo token chứ không theo request**: provider tính quota theo token/phút, request 8 000 token khác request 72 token. Trừ trước input token ước lượng + `max_tokens`, hoàn phần không dùng khi stream xong, đặt quota thấp hơn quota provider để chặn trước 429 (B3).
3. **Khi Redis lỗi**: fail-open về bucket cục bộ (quota / số replica), có metric và cảnh báo, trả `retry-after` cho client.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau (`results/before/ramp.csv` so với `results/ramp.csv`; mỗi bậc 6 s, Poisson chia đều 3 tenant).

| offered (req/s) | starter goodput | starter p95 TTFT | bản nộp goodput | bản nộp p95 TTFT | bản nộp good_rate |
|---:|---:|---:|---:|---:|---:|
| 4 | 3,5 | 156 | 3,5 | 157 | 1,0 |
| 8 | 6,33 | 188 | 6,33 | 172 | 1,0 |
| 12 | 11,83 | 375 | 11,83 | 375 | 1,0 |
| 16 | **17,5** | 688 | **17,33** | 531 | 0,9905 |
| 20 | 8,5 | 1390 | 16,83 | 625 | 0,8707 |
| 24 | 9,17 | 2922 | 16,5 | 687 | 0,6828 |
| 28 | **3,17** | 4984 | **17,5** | 641 | 0,5932 |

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

- **Starter**: đầu gối giữa 16 và 20 req/s (`first_step_below_slo_rps` = 20, `max_goodput_rps` = 17,5). Qua đầu gối goodput **sụp** 17,5 → 3,17 dù success vẫn 1,0: hàng đợi trước 6 slot dài dần, p95 lên 4 984 ms. Đây là goodput collapse của tải open-loop.
- **Bản nộp**: đầu gối ở cùng chỗ vì capacity là của provider, nhưng sau đầu gối goodput **đi ngang** 16,5–17,5 và p95 ≤ 687 ms: phần vượt capacity bị shed ngay. Ở 28 req/s goodput = 100% `max_goodput_rps` (ngưỡng ≥ 80%).
- `max_inflight` là đánh đổi: 12 (`steps/c2-shed/ramp.csv`) shed ~3% ngay ở 16 req/s (good_rate 0,9714); 16 (`steps/c3-inflight16/ramp.csv`) để p95 sát 650 ms nên chốt độ trễ bật/tắt liên tục, goodput ở 16 còn 15,83. Chọn 14 (`steps/d1-inflight14`).

**D2.** Kiểm Little's law.

Từ `results/baseline.requests.jsonl` (slot rảnh), W trung bình = **382,6 ms** (TTFT 127,8 ms + 31 × TPOT 8,22 ms).

- Thông lượng tối đa = S / W = 6 / 0,3826 ≈ **15,7 req/s**. Đo được `max_goodput_rps` = 17,5; lệch ~11% vì bậc "16" thực có 105 request / 6 s do Poisson và hàng đợi ngắn được xả sau cửa sổ: 6 × 15,7 ≈ 94 + ~8 request đang chờ ≈ 102–105, khớp 104 request 200 ở bậc 16 trong `results/ramp.csv`.
- `L = λ·W` trên `results/fairness.requests.jsonl`: 140 request / 10 s, W = 0,449 s ⇒ **L ≈ 6,3**, gần đúng 6 slot bận, hầu như không xếp hàng. Starter (`results/before/fairness.requests.jsonl`): W = 5,9 s ở ~15,7 req/s ⇒ L ≈ 93, tức ~87 request chờ; chờ dự đoán 87 / 15,7 ≈ 5,5 s khớp TTFT trung bình đo 5,64 s.
- Hệ quả: TTFT ≤ 800 ms cần chờ ≤ ~0,65 s ⇒ hàng đợi ≤ 10; chọn 8 chờ + 6 decode = `max_inflight` 14 để chừa đuôi cho p95.

**D3.** Số replica cho 60 req/s.

Giả định: request như lab (72 input, 32 output token), Poisson, một replica provider = pool `main-large` 6 slot, policy như bản nộp.

1. Mỗi replica provider chạy ở **12 req/s** (ρ ≈ 0,77): `results/ramp.csv` cho p95 375 ms, good_rate 1,0; sát 15,7 thì p95 đã 531–688 ms.
2. 60 / 12 = 5, cộng 1 dự phòng N+1 ⇒ **6 replica `main-large`** (36 slot).
3. Fallback: `fallback-small` 12 slot, W ≈ 0,17 s ⇒ ~69 req/s/replica ⇒ **2 replica** (N+1) gánh đủ 60 req/s khi `main-large` sập.
4. Gateway chỉ làm I/O; L = 60 × 0,45 ≈ 27 request đồng thời. **3 replica gateway**, giả định mỗi cái chịu ≥ 30 req/s (một gateway nhận 28 req/s ở ramp mà không nghẽn), chết 1 còn 60. `max_inflight` tính lại theo pool chung (6 × 14 / 3 ≈ 28/gateway), bucket chuyển sang Redis (C3).
5. Quota: 60 000 token/phút/key ÷ 72 ≈ 13,9 req/s/key ⇒ cần ≥ 5 key hoặc nâng quota.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`, `results/alerts.json`).

Burn b = tỉ lệ lỗi / 1%. Cửa sổ W phút ở burn b tiêu `b × W / 43 200` budget.

| Rule | Severity | Dài / ngắn | Ngưỡng | Budget tiêu | Hết budget sau | Kết quả |
|---|---|---|---:|---:|---|---|
| `page-fast` | page | 60 / 5 phút | 14,4 | **2%** | 50 giờ | `fast_burn` sau **34 phút** |
| `page-slow` | page | 360 / 30 phút | 6 | **5%** | 5 ngày | `slow_burn` sau **273 phút** |
| `ticket-chronic` | ticket | 4 320 / 360 phút | 1 | **10%** | 30 ngày | `chronic` sau **2 200 phút**, không page |

`summary`: `fast_burn_paged`, `slow_burn_paged`, `chronic_ticketed` = `true`; `chronic_paged`, `blip_paged` = `false`; `noise_pages` = 0.

- **Page hay ticket**: tiêu 2%/giờ hoặc 5%/6 giờ thì hết budget tháng trong 2–5 ngày, đáng đánh thức người; 10% trong 3 ngày còn ~27 ngày nên ticket là đủ.
- **Độ trễ phát hiện khớp lý thuyết** m = W × ngưỡng / b: `fast_burn` (b ≈ 25) 60 × 14,4 / 25 ≈ 35, đo 34; `slow_burn` (b = 8) 270, đo 273; `chronic` (b = 2) 2 160, đo 2 200.
- **Không page vì nhiễu**: `blip` (30% lỗi trong 3 phút) vượt ngưỡng ở cửa sổ 5 phút nhưng cửa sổ 60 phút chỉ ~1,5. Luật starter (5 phút, burn 1) page ngay phút 0 nhưng cũng page `blip`, `chronic` và 5 lần nhiễu (`results/before/alerts.json`).
- **Cửa sổ ngắn = 1/12 cửa sổ dài** để cảnh báo tự resolve ≤ 5 phút sau khi hết sự cố, thay vì ~25 phút.
- **Đánh đổi đã đo**: thêm luật 15 / 2 phút ×14,4 rút page `fast_burn` từ 34 xuống **8 phút**, vẫn 0 nhiễu (`results/steps/e1-fast15/alerts.json`). Chưa đưa vào bản nộp vì nhạy hơn chuẩn Workbook và mới kiểm trên một timeline; để thành action item ở E3.

**E2.** Runbook: cảnh báo `page-fast` (burn > 14,4 ở cả 60 và 5 phút).

*Ý nghĩa*: đang tiêu ≥ 2% budget/giờ, giữ nguyên thì hết trong ≤ 50 giờ. Mục tiêu: đưa burn dưới 14,4 trong 30 phút.

1. **Xác nhận (≤ 5 phút)**: ack. Xem dashboard: tỉ lệ lỗi 5/60 phút, burn, p95 TTFT, req/s theo tenant. Kiểm số request đủ lớn (không phải 3/5 request ban đêm) và mọi replica `GET /readyz` = 200.
2. **Khoanh vùng bằng log JSON** 15 phút gần nhất, đếm theo `status` + `reason`:
   - `provider_502/503/504` → provider/model lỗi; xem `model`, `attempts` (= `max_attempts` là retry đã hết), `fallback`.
   - `breaker_open` → breaker mở; fallback có đỡ không (`fallback = true`, status 200).
   - `provider_429` → hết ITPM; xem `input_tokens` và tenant nào tăng.
   - `shed` hoặc `ttft_ms` cao → quá tải; `tenant_rate_limit` dồn vào một tenant → noisy neighbour.
   - Lấy vài `correlation_id` lỗi để tra span (`gen_ai.request.model`, `gen_ai.response.model`, `http.response.status_code`).
3. **Giảm thiểu, rủi ro thấp trước** (mỗi bước chờ 5 phút xem cửa sổ 5 phút):
   1. Provider lỗi mà `fallback_share` ≈ 0: ép fallback (tạm đặt `primary_model = fallback-small`), ghi thời điểm degrade.
   2. Một tenant gây quá tải: siết bucket tenant đó hoặc tạm khoá `batch`, giữ `shop`/`bank`.
   3. Quá tải chung: scale theo D3, giữ shedding, không nới `max_inflight`.
   4. 429 từ provider: không tăng retry; xin nâng quota, tách key cho tenant lớn.
   5. Vừa deploy trước khi lỗi: rollback trước, điều tra sau.
4. **Escalate** cho incident commander và provider nếu sau 30 phút burn vẫn > 14,4, budget tháng đã tiêu > 5%, burn > 50, hoặc fallback cũng lỗi. Cập nhật chủ tenant mỗi 30 phút.
5. **Đóng** khi cảnh báo resolve, lỗi 30 phút về nền (~0,1%) và đã gỡ biện pháp tạm mà burn không tăng lại. Ghi budget đã tiêu; > 2% thì viết postmortem.

**E3.** Postmortem không đổ lỗi: sự cố `fast_burn`.

*Tỉ lệ lỗi 25% trên agent CSKH, 60 phút, dữ liệu mô phỏng `lab.py burn`.*

**Tóm tắt.** Trong 60 phút, 25% request `/chat` của cả ba tenant trả 503. `page-fast` bắn sau 34 phút. Lỗi dừng khi provider khôi phục, lúc biện pháp fallback đang được áp dụng.

**Tác động.** Tiêu **4,66%** budget 30 ngày (`budget_consumed` = 0,0466, `results/alerts.json`); ~¼ câu trả lời trong giờ cao điểm (~300 req/phút) bị lỗi, trong đó ~2,6% budget tiêu trước khi page. Không mất dữ liệu.

**Timeline** (phút từ lúc bắt đầu; mốc sau phút 34 là diễn tập theo E2):
- 00: provider trả 503 cho ~25% request tới `main-large`.
- 00–34: retry không cứu được, breaker không mở; cửa sổ 60 phút chưa đạt 14,4.
- 34: `page-fast` bắn. 38: ack, log cho thấy `provider_503`, `attempts = 3`, `fallback = false`.
- 50: quyết định ép `primary_model = fallback-small`. 58: bắt đầu rollout.
- 60: provider khôi phục. 65: cảnh báo resolve. 90: trả cấu hình, đóng sự cố.

**Nguyên nhân gốc (giả định).** Một shard `main-large` phía provider lỗi sau deploy và nhận ~25% traffic theo hash phiên. Retry rơi vào cùng shard nên chỉ tăng tải; breaker mở theo 5 lỗi **liên tiếp**, mà với 25% lỗi xen kẽ xác suất đó chỉ ~0,1%, nên fallback không được dùng. Hệ thống làm đúng cấu hình; cấu hình chưa tính tới lỗi một phần có tương quan.

**Làm tốt.** Cảnh báo page đúng, không page nhầm (`noise_pages` = 0); log có `reason`/`attempts`/`fallback` giúp khoanh vùng trong 4 phút.

**Cần cải thiện.** 34 phút mới page là lâu với sự cố 60 phút; ép fallback mất 20 phút vì thao tác tay; breaker không nhạy với lỗi một phần.

| Action item | Chủ sở hữu | Hạn |
|---|---|---|
| Thêm luật page 15 / 2 phút ×14,4 sau khi kiểm trên dữ liệu thật (thử nghiệm: page sau 8 phút, `results/steps/e1-fast15/alerts.json`) | SRE on-call lead | 2 tuần |
| Breaker theo tỉ lệ lỗi cửa sổ trượt (> 20% trên ≥ 20 request) | Nhóm gateway | 1 sprint |
| Lần retry cuối chuyển sang fallback model | Nhóm gateway | 1 sprint |
| Công tắc "ép fallback" một lệnh | Nhóm platform | 1 tuần |
| Game day mỗi quý với lỗi 25% có tương quan | SRE lead | quý tới |

## Ghi chú dùng AI

Dùng Claude Code (Anthropic) để tra cứu khái niệm (multiwindow burn rate, full jitter), gợi ý script đọc log JSON và góp ý câu chữ. Số liệu được đối chiếu lại với `results/` sau khi chạy `lab.py`; các phép tính ở A2, D2, E1 được tự kiểm tra lại. Không đưa key hay dữ liệu thật vào prompt.

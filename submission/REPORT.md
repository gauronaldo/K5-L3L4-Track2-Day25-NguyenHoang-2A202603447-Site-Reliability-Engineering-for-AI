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

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | _(điền)_ | _(điền)_ | _(điền)_ |
| _(điền)_ | _(điền)_ | _(điền)_ | _(điền)_ |

**B2.** Status được retry và lý do: _(điền)_

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`: _(điền)_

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

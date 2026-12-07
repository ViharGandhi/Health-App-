# Health Age: Google Coachable Health Age (CHA), verified spec

Source: Lee, Esmaeilpour, … Metwally, "Personalized health coaching via coachable
health age and counterfactual wearable trajectories", arXiv:2611.08568v1
(https://arxiv.org/html/2611.08568v1, §4.1.1–4.1.5, §4.1.8, Appendix C.1 Supp. Table 1).
Preprint; code "to be released upon publication" (none found on 6 Dec 2026).
Verified by reading the paper section by section; the last ~23% of the HTML was not read.

## Formula

```
G = 0.1                       # ~10% mortality increase per year of age
Delta = (1/G) * Σ w_i · ln HR_i          # no cap, no shrinkage, no renormalisation
HealthAge = max(18.0, Age + Delta)       # §4.1.5 global lower bound

Core domains (fixed weights from R·w = 1 on WEAR-ME, clipped to [0, 1]):
  rhr   w=0.7066  0 if r<=60; (r-60)/10·ln1.08 if r<=70; ln1.08 + (r-70)/20·(ln1.33-ln1.08)
  steps w=0.4773  (min(s,9000) - 8000)/1000 · ln0.88          # no floor
  sleep w=0.8790  (6-h)·ln1.20 if h<6; 0 if h<=9; (h-9)·ln1.34  # no caps
  azm   w=0.6950  0 (<115); (a-115)/130·ln0.76 (<=245);
                  ln0.76 + (a-245)/173·(ln0.71-ln0.76) (<=418);
                  ln0.71 + (a-418)/82·(ln0.68-ln0.71) (<=500); ln0.68 (>500)
Optional domains (w=1 when measured, else 0):
  vo2   ((vo2 - (79.9 - 0.39·Age - 13.7·Female - 0.127·Weight_lb))/3.5) · ln0.88
        — paper specifies measured run VO2max only
  sleep regularity (SD of sleep midpoint, min, capped at 120):
        0 (<=30); (sd-30)/30·ln1.16 (<=60); ln1.16 + (sd-60)/30·(ln1.52-ln1.16) (<=90);
        ln1.52 + (sd-90)/30·(ln2.11-ln1.52)
  insulin resistance: ln2.0 if a separate predicted-IR model says so — not used here
```

Inputs per 90-day window: mean daily steps, mean main-sleep hours, mean daily-minimum
heart rate (the paper's resting-HR proxy), mean weekly AZM = fairly active + 2 × very
active minutes. A valid week has ≥2 days with complete activity, sleep and HR data; a
window counts only with ≥5 valid weeks.

## Open points (our decisions, documented when implemented)
- Resting HR above 90: Supp. Table 1 names knots at 70 and 90, Eq. 3 continues linearly.
- Resting HR source: paper uses the daily minimum of minute HR; Google's daily RHR differs.
- A missing core domain has no stated rule (drop it, or no result).
- Fitbit's estimated VO2 max is not validated by the paper.
- Sleep-midpoint SD: number of nights and midpoint definition not stated.

## Unit-test cases (core weights; Delta = 10 · Σ w·lnHR)
| # | RHR, steps, sleep h, AZM | Delta (years) |
|---|---|---|
| 1 | 60, 8000, 7.5, 100 | 0.000 |
| 2 | 65, 8000, 7.5, 100 | +0.272 |
| 3 | 80, 12000, 7.5, 500 | −2.011 |
| 4 | 60, 8000, 5, 100 | +1.603 |
| 5 | 60, 8000, 10.5, 100 | +3.859 |
| 6 | 60, 4000, 7.5, 100 | +2.441 |
| 7 | 60, 8000, 7.5, 330 | −2.140 |
| 8 | 60, 8000, 7.5, 459 | −2.530 |
| 9 | 75, 6000, 5, 60 | +3.735 |
| 10 | 100, 8000, 7.5, 100 | +2.751 (uncapped) / +2.015 (capped at 90) |

Optional: sleep-midpoint SD 75 → +2.836; SD 150 → +7.467; VO2 48.44 at age 40, male,
180 lb → −2.557; age 20 with Delta −5 → HealthAge 18.0.
Paper's own anchors: steps ≥9000 → −0.61; AZM ≥500 → −2.68; SD ≥120 → +7.47; −1.28 per MET.
Hand-computed: confirm every value in code.

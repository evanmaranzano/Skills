# CI/CD 接入与定时巡检模板

## 1. 准入评测 GitHub Actions（`onboarding-gate.yml`）

```yaml
name: Onboarding Gate Evaluation
on:
  workflow_dispatch:
    inputs:
      provider_config:
        required: true
        default: "configs/provider.example.yaml"
      baseline_path:
        required: false
        default: ""
      enable_safety:
        type: boolean
        default: false
      with_stress:
        type: boolean
        default: false

jobs:
  evaluate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v3
      - name: Install WeasyPrint system deps
        run: |
          sudo apt-get update
          sudo apt-get install -y libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 fonts-noto-cjk
      - name: Run Onboarding Evaluation
        env:
          VENDOR_API_KEY: ${{ secrets.VENDOR_API_KEY }}
        run: |
          EXTRA=""
          [ -n "${{ inputs.baseline_path }}" ] && EXTRA="$EXTRA --baseline ${{ inputs.baseline_path }}"
          [ "${{ inputs.enable_safety }}" = "true" ] && EXTRA="$EXTRA --enable-safety"
          [ "${{ inputs.with_stress }}" = "true" ] && EXTRA="$EXTRA --with-stress"
          uv run --project ~/.agents/skills/llm-onboarding-eval --extra weasyprint eval-gate run \
            --config "${{ inputs.provider_config }}" \
            --out-dir runs $EXTRA
      - name: Upload Vendor PDF (Sanitized)
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: vendor-evaluation-report
          path: |
            runs/*/summary.json
            runs/*/report_vendor_*.pdf
      - name: Upload Internal Debug HTML (Restricted)
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: internal-debug-report
          path: runs/*/report_internal_*.html
```

## 2. 定时巡检与漂移告警（`nightly-patrol.yml`）

```yaml
name: Nightly Patrol & Drift Alert
on:
  schedule:
    - cron: "0 19 * * *" # 北京时间每日 03:00
  workflow_dispatch:

jobs:
  patrol:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v3
      - name: Run patrol & notify on drift
        env:
          VENDOR_API_KEY: ${{ secrets.VENDOR_API_KEY }}
          FEISHU_WEBHOOK: ${{ secrets.FEISHU_WEBHOOK }}
        run: |
          uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate run \
            --config configs/provider.prod.yaml --out-dir runs --run-id curr_patrol || true
          if [ -f runs/last_good/summary.json ]; then
            uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate notify \
              --prev runs/last_good/summary.json \
              --curr runs/curr_patrol/summary.json \
              --channel feishu --webhook "$FEISHU_WEBHOOK"
          fi
```

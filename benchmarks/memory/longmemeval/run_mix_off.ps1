$env:LME_NS_SUFFIX='_mix'
Set-Location $PSScriptRoot
python run_longmemeval.py answer --limit 120 --results-dir results/mix_twr_off
python run_longmemeval.py judge  --limit 120 --results-dir results/mix_twr_off
python run_longmemeval.py score  --limit 120 --results-dir results/mix_twr_off
Write-Output "ARM_M_OFF_DONE"

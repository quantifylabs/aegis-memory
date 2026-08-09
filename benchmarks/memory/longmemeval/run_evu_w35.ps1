$env:LME_NS_SUFFIX='_evu'
Set-Location $PSScriptRoot
python run_longmemeval.py answer --limit 120 --results-dir results/evu_twr_w35
python run_longmemeval.py judge  --limit 120 --results-dir results/evu_twr_w35
python run_longmemeval.py score  --limit 120 --results-dir results/evu_twr_w35
Write-Output "ARM_N_W35_DONE"

# top_k sweep with trust-weighted ranking enabled.
# k=15 is omitted deliberately: with a uniform-provenance corpus, TWR retrieval is
# byte-identical to the TWR-off baseline, so the k=15 control comes free from the
# existing full run (results/full) restricted to the same seeded subsample.
$py  = "C:\aegis-single-source-of-truth\aegis-memory-main\.venv-bench\Scripts\python.exe"
$dir = "C:\aegis-single-source-of-truth\aegis-memory-main\benchmarks\memory\longmemeval"
$limit = 120

foreach ($k in 30, 50) {
    $out = "$dir\results\sweep_k$k"
    Write-Output "=== top_k=$k (n=$limit, TWR on) ==="
    foreach ($phase in "answer", "judge", "score") {
        & $py "$dir\run_longmemeval.py" $phase --limit $limit --top-k $k --results-dir $out
        if ($LASTEXITCODE -ne 0) { Write-Output "PHASE FAILED: $phase k=$k"; break }
    }
}
Write-Output "=== SWEEP COMPLETE ==="

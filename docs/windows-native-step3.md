# STEP 3 Windows ネイティブ CUI 検証手順

基準は `601896c`。STEP 2 では Windows 11・RTX 5070 Ti・ドライバー 621.47・Python 3.12.10 で、4モデルの CUDA 初期化と20ページ・376行の新規 OCR が確認済み。STEP 3 の一気通貫試験は、下記の手順で Windows 実機上で行う。

## 1. ブランチを更新して CUI を起動する

STEP 2 で作った Windows 用クローンと venv を使う。PDF は STEP 0 と同じ `ピラミッド２_先頭20ページ.pdf` を Windows の `Documents` に用意する。NVIDIA ドライバーと LM Studio を Windows 側で起動できるようにしておく。

```powershell
Set-Location (Join-Path $HOME 'ndlocr-win-step2')
git pull --ff-only origin feature/windows-native
if ($LASTEXITCODE -ne 0) { throw 'git pull failed' }
$Py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $Py -m pip check
if ($LASTEXITCODE -ne 0) { throw 'pip check failed' }
$Launch = (Resolve-Path .\PIPELINE\run_ndlocr_pipeline.ps1).Path
$Config = Join-Path (Get-Location).Path 'PIPELINE\pipeline_config.windows.toml'
if (!(Test-Path -LiteralPath $Config)) {
    Copy-Item -LiteralPath .\PIPELINE\pipeline_config.windows.toml.example -Destination $Config
}
$Pdf = (Resolve-Path (Join-Path $HOME 'Documents\ピラミッド２_先頭20ページ.pdf')).Path
$ExpectedSource = '0ba8be2e09a4f48a572a0b5c0b4339c449bae572ec32ea9dc1eca2aca5bf47a3'
if ((Get-FileHash -LiteralPath $Pdf).Hash -ine $ExpectedSource) { throw 'Fixture PDF SHA-256 mismatch' }
$Root = Join-Path (Get-Location).Path ('OUTPUT\Windows 検証 ' + [Guid]::NewGuid().ToString('N'))
$Work = Join-Path $Root '作業'
$Out = Join-Path $Root '成果物'
& $Launch --config $Config --check --work-dir $Work --output-dir $Out
if ($LASTEXITCODE -ne 0) { throw 'Font or CUDA check failed' }
```

`--check` で日本語フォントと4モデルの CUDA 初期化を確認する。Windows に日本語補助フォントがない場合は、Windows のオプション機能で追加する。`powershell.exe` のスクリプト実行ポリシーによりランチャーが拒否されたときは、同じ引数を使って `& $Py -X utf8 -u .\PIPELINE\pipeline_windows.py …` と直接起動できる。

設定ファイルは UTF-8 の TOML。既存の Linux／WSL2 用 Bash 設定とは独立している。PowerShell の環境変数が TOML より優先される。API キーが必要な場合は `LLM_API_KEY` を環境変数で渡す。既定の接続先は同じ Windows 上の `http://127.0.0.1:1234/v1`。外部 API を使用する場合は接続先とモデルを明示する。

## 2. 実際の LM Studio で一気通貫処理する

LM Studio で画像入力対応モデルを1つロードし、ローカルサーバーを起動する。STEP 0 と同じモデルで比較する場合は `qwen/qwen3-vl-8b` を選ぶ。`auto` はロード済みの画像入力対応モデルを選択する。

```powershell
$env:LLM_MODEL = 'auto'
& $Launch --config $Config --check-lm
if ($LASTEXITCODE -ne 0) { throw 'LM Studio model check failed' }
```

`[OK] LM Studio` が出たらモデルをアンロードする。次のコマンドを対話的に実行し、GPU 引き継ぎの表示が出たら LM Studio に同じモデルをロードして Enter を押す。

```powershell
& $Launch --config $Config --work-dir $Work --output-dir $Out -- $Pdf
if ($LASTEXITCODE -ne 0) { throw "Pipeline failed with exit code $LASTEXITCODE" }
$Stem = [IO.Path]::GetFileNameWithoutExtension($Pdf)
$ReportPath = Join-Path $Out "${Stem}_pipeline_report.json"
$Report = Get-Content -LiteralPath $ReportPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Validation = Get-Content -LiteralPath (Join-Path $Report.stages.stage3_v1_4.dir 'pdf_validation.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$Report.stages.ndlocr.verification
$Report.correction_status
$Validation | Select-Object status, page_count, text_char_ratio, replacement_search_hits, replacement_search_total, full_line_search_hits, full_line_search_total
Get-ChildItem -LiteralPath $Out
```

新規 OCR が行われたことは初回の OCR ページ進捗と OCR ログで確認する。キャッシュの再利用は `[RESUME] NDLOCR verified` と区別する。GPU 引き継ぎ時には `nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv` などで OCR プロセスの残留がないことを確認する。

Linux の基準は20ページ・376行。Linux の保存済み OCR JSON をコピーして比較する場合は、入力パスや改行の差を除き、ページごとの行順、文字列、座標、信頼度を含む `contents` を比較する。

```powershell
$Reference = Join-Path $HOME 'Documents\ndlocr-step3-reference'
$LinuxOcr = Get-Content -LiteralPath (Join-Path $Reference "$Stem.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$WinOcr = Get-Content -LiteralPath $Report.stages.ndlocr.json -Raw -Encoding UTF8 | ConvertFrom-Json
$LinuxLines = ConvertTo-Json -Depth 50 -Compress -InputObject $LinuxOcr.contents
$WinLines = ConvertTo-Json -Depth 50 -Compress -InputObject $WinOcr.contents
$LinuxLines -ceq $WinLines
```

PDF はページ数一致、文字数比0.98〜1.02、校正行と全 OCR 行の検索成功率100%、サンプル描画差分率0.0005以下が現行の合格条件。実 LM Studio での判定や修正文は、モデルや応答により保存済み結果と異なり得る。`PARTIAL` は未判定行に元の OCR を保持した結果として記録する。

## 3. 保存済み応答から Stage 0〜3 を再現する

これは Linux 基準の OCR JSON と保存済み LLM 応答を使うオフライン再現。手順2の Windows 新規 OCR・実 LLM 試験とは別に記録する。STEP 0 の参照資料を Windows の `Documents\ndlocr-step3-reference` に次の構成でコピーする。PDF は手順1の同じファイルを使う。

| Windows の参照資料 | Linux 基準データ |
| --- | --- |
| `ピラミッド２_先頭20ページ.json` | STEP 0 の OCR キャッシュ `PIPELINE/work/.cache/ocr/<key>/NDLOCR/output/ピラミッド２_先頭20ページ.json` |
| `stage1\batch_*.json` | STEP 0 の `PIPELINE/work/.cache/stage1/<key>/` の7バッチ |
| `stage2\candidate_*.json` | STEP 0 の `PIPELINE/work/.cache/stage2/<key>/` の60候補 |

```powershell
$Reference = Join-Path $HOME 'Documents\ndlocr-step3-reference'
$Stem = [IO.Path]::GetFileNameWithoutExtension($Pdf)
$Replay = Join-Path (Get-Location).Path ('OUTPUT\保存応答 ' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Replay | Out-Null
$Offline = Join-Path $Replay 'offline_stage.py'
@'
from pathlib import Path
import runpy, sys, urllib.request

def blocked(*args, **kwargs):
    raise RuntimeError("Saved response missing or signature mismatch. Network is disabled.")

urllib.request.urlopen = blocked
script = Path(sys.argv.pop(1)).resolve()
sys.argv[0] = str(script)
sys.path.insert(0, str(script.parent))
runpy.run_path(str(script), run_name="__main__")
'@ | Set-Content -LiteralPath $Offline -Encoding UTF8

$OldReasoning = $env:LLM_REASONING_EFFORT
$OldCache1 = $env:NDLOCR_STAGE1_CACHE_DIR
$OldCache2 = $env:NDLOCR_STAGE2_CACHE_DIR
try {
    $env:LLM_REASONING_EFFORT = 'none'
    $env:NDLOCR_STAGE1_CACHE_DIR = Join-Path $Replay 'cache1'
    $env:NDLOCR_STAGE2_CACHE_DIR = Join-Path $Replay 'cache2'
    Copy-Item -LiteralPath (Join-Path $Reference 'stage1') -Destination $env:NDLOCR_STAGE1_CACHE_DIR -Recurse
    Copy-Item -LiteralPath (Join-Path $Reference 'stage2') -Destination $env:NDLOCR_STAGE2_CACHE_DIR -Recurse
    $InputJson = Join-Path $Reference "$Stem.json"
    $Stage1 = Join-Path $Replay "stage1\$Stem"
    $Stage2 = Join-Path $Replay 'stage2'
    $Stage3 = Join-Path $Replay 'stage3'
    & $Py -X utf8 $Offline .\PIPELINE\stages\stage0.py --json $InputJson --pdf $Pdf --out (Join-Path $Replay 'stage0')
    if ($LASTEXITCODE -ne 0) { throw 'Offline Stage 0 failed' }
    & $Py -X utf8 $Offline .\PIPELINE\stages\stage1_v1_4.py --json $InputJson --pdf $Pdf --out $Stage1 --model 'qwen/qwen3-vl-8b' --base-url 'http://127.0.0.1:1/v1'
    if ($LASTEXITCODE -ne 0) { throw 'Offline Stage 1 failed' }
    & $Py -X utf8 $Offline .\PIPELINE\stages\stage2_v2.py (Join-Path $Stage1 'suspects_stage1.json') --out-root $Stage2 --model 'qwen/qwen3-vl-8b' --base-url 'http://127.0.0.1:1/v1'
    if ($LASTEXITCODE -ne 0) { throw 'Offline Stage 2 failed' }
    & $Py -X utf8 $Offline .\PIPELINE\stages\stage3_v1_4.py (Join-Path $Stage2 "$Stem\corrections_stage2_v2.json") --source-json $InputJson --source-pdf $Pdf --output-dir $Stage3
    if ($LASTEXITCODE -ne 0) { throw 'Offline Stage 3 failed' }
} finally {
    $env:LLM_REASONING_EFFORT = $OldReasoning
    $env:NDLOCR_STAGE1_CACHE_DIR = $OldCache1
    $env:NDLOCR_STAGE2_CACHE_DIR = $OldCache2
}
```

Linux 基準は Stage 0 が21候補、Stage 1 が7バッチ・60候補、Stage 2 が60判定（KEEP 31、REPLACE 23、UNREADABLE 6、UNRESOLVED 0）、Stage 3 が校正行23/23・全行376/376。Windows で PDFium や PNG の差によりチェックポイント署名が一致しない場合、再現は停止する。署名を書き換えず、差が出た段階を記録する。

## 4. 中断・排他・GPU エラーを確認する

- 同じ `$Work` と `$Out` を使った新規実行が OCR または GPU 引き継ぎ待ちのとき、別の PowerShell から同じコマンドを起動する。後から起動した実行は `別のパイプラインが使用中です` と終了コード1を返す。
- OCR 処理中に Ctrl+C を押し、終了コード130、残存 OCR プロセスがないこと、未完了 OCR の成功チェックポイントがないことを確認する。同じ引数での再実行時、完了・検証済みの OCR や校正チェックポイントは再利用される。Stage 3 の公開処理中に Ctrl+C を押した場合は、成果物とレポートの保存を終えてから中断する。
- 完了したジョブについて LM Studio への再接続も省略する試験では、パイプラインレポートの `llm_model` を `$env:LLM_MODEL` に設定して再実行する。`auto` のままなら、ロード済みモデルを確認してから校正結果を再利用する。
- 完了後の再実行では原本と検証済み PDF の SHA-256 が変わらないことを確認する。別内容の同名成果物がある場合は既存データを保持し、別出力先を選ぶか衝突を報告する。

GPU 初期化失敗の試験では空の作業領域を用意して実行する。

```powershell
$Denied = Join-Path $Root 'GPU 非表示'
$Previous = $env:CUDA_VISIBLE_DEVICES
try {
    $env:CUDA_VISIBLE_DEVICES = '-1'
    & $Launch --config $Config --work-dir (Join-Path $Denied 'work') --output-dir (Join-Path $Denied 'out') -- $Pdf
    $Code = $LASTEXITCODE
    if ($Code -ne 1) { throw "Expected error exit 1, got $Code" }
    $Unexpected = Get-ChildItem -LiteralPath $Denied -Recurse -File |
        Where-Object { $_.Name -eq 'checkpoint.json' -or $_.Name -like '*_pipeline_report.json' -or $_.Extension -eq '.pdf' }
    if ($Unexpected) { throw 'Unexpected successful artifact or checkpoint' }
} finally {
    $env:CUDA_VISIBLE_DEVICES = $Previous
}
```

Windows 固有のロック、Job Object、UTF-8 出力、上書き防止のテストと PDFium の検証用テストは、Windows 側でも直接実行できる。

```powershell
& $Py -X utf8 -m unittest discover -s tests -p test_windows_cui.py -v
& $Py -X utf8 -m unittest discover -s tests -p test_pdfium_v5.py -v
```

## 実装と Linux 回帰検証

- PowerShell ランチャーと TOML を追加し、同じ `ndlocr_pipeline.py` へ渡す構成にした。Windows では1バイトの排他ロック、Job Object による子プロセス回収、UTF-8、GDI による日本語フォント確認、生成先のリンク・ジャンクション検査、既存ファイルを上書きしない公開処理を使用する。Linux／WSL2 の Bash 設定と POSIX の実行方式、OCR エンジンとプロンプト、依存バージョン、Stage 3 の検証基準を維持した。
- Linux で既存49件と追加9件が成功した。Windows 専用テスト4件は QEMU 実機で実行する。ランチャーの `--check-lm` はループバック上のテスト用モデル一覧で確認した。
- Linux Mint 22.1・RTX 5070 Ti で4モデルの CUDA 初期化と20ページ・376行の新規 OCR に成功した。OCR JSON・生 TXT・初期検索可能 PDF の SHA-256 が基準と一致し、終了後の GPU 使用量は開始時と同じ 2 MiB に戻った。GPU が見えない環境では終了コード1で停止し、成功チェックポイントや成果物を作成しなかった。
- Linux で保存済み応答から Stage 0〜3 を再現した。キャッシュとジョブキーは一致し、補正 JSON・TXT・PDF の SHA-256 が STEP 2 と一致した。校正行23/23・全行376/376を検索でき、全20ページの描画差分率は0.0だった。実 LM Studio による STEP 3 の校正試験は Windows 実機で行う。
- Windows 固有 API の仕様。[ジョブ オブジェクト](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)・[コンソールの中断シグナル](https://learn.microsoft.com/en-us/windows/console/generateconsolectrlevent)・[Windows のファイルロック](https://docs.python.org/3.12/library/msvcrt.html#msvcrt.locking)・[日本語フォントの列挙](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-enumfontfamiliesexw)

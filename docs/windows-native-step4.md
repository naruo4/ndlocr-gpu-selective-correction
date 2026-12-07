# STEP 4 Windows ネイティブ Web GUI

STEP 3 の Windows 実機では、CUDA OCR 20ページ・376行、LM Studio の Qwen3.5-4B による校正、校正行23/23・全行376/376の検索を確認済み。STEP 4 はそのパイプラインを既存 Web GUI から起動する。保存応答による **OS 間** の再現性検証は STEP 6 で行う。

## 1. PowerShell から起動する

STEP 3 の Windows 用クローン、Python 3.12 x64 の venv、セットアップ済みのエンジンを使う。

```powershell
Set-Location (Join-Path $HOME 'ndlocr-win-step2')
git pull --ff-only origin feature/windows-native
if ($LASTEXITCODE -ne 0) { throw 'git pull failed' }
$Py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $Py -m pip check
if ($LASTEXITCODE -ne 0) { throw 'pip check failed' }
$Gui = (Resolve-Path .\WEBUI\run_webui.ps1).Path
& $Gui --port 7861
```

ブラウザーで `http://127.0.0.1:7861/` を開く。Windows の実行ポリシーで PowerShell スクリプトが拒否される場合は、同じ場所から `& $Py -X utf8 -u .\WEBUI\server.py --port 7861` で起動できる。Web UI はループバックにだけバインドする。

画面の **GPU・動作環境を確認** を押し、日本語フォント・依存関係・4つの CUDA モデルの確認が完了することを確認する。

## 2. 日本語のファイル名で新規処理する

別の PowerShell を開き、STEP 3 と同じ PDF を新しい名前でコピーする。PDF のバイトは同じでも名前を変えると新規ジョブになり、STEP 3 で生成した OCR キャッシュを使わずに検証できる。

```powershell
$Pdf = (Resolve-Path (Join-Path $HOME 'Documents\ピラミッド２_先頭20ページ.pdf')).Path
$Original = (Get-FileHash -LiteralPath $Pdf).Hash
if ($Original -ine '0ba8be2e09a4f48a572a0b5c0b4339c449bae572ec32ea9dc1eca2aca5bf47a3') {
    throw 'Fixture PDF SHA-256 mismatch'
}
$Fresh = Join-Path $HOME ('Documents\GUI 検証 ' + [Guid]::NewGuid().ToString('N') + '.pdf')
Copy-Item -LiteralPath $Pdf -Destination $Fresh
$Fresh
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv
```

1. LM Studio のローカル API を起動し、初期 OCR の間は校正モデルをアンロードする。
2. GUI で `$Fresh` に表示された PDF を選び、保存先フォルダー名に `GUI 校正結果` を指定する。LM Studio モード、接続先 `http://127.0.0.1:1234/v1`、解像度300 DPIで処理を開始する。
3. OCR のページ進捗が進み、「LM Studio 待ち」へ切り替わることを確認する。この時点で `nvidia-smi` を実行し、OCR の子プロセスが残っていないことを確認する。
4. LM Studio で Qwen3.5-4B をロードして GUI の **再開** を押す。Stage 1・2 の進捗と Stage 3 の検証を確認する。
5. GUI の成果物リンクから補正 PDF とレポートを取得する。20ページ、全 OCR 行376/376、校正行の検索成功率100%を確認する。同じ判定が得られた場合の STEP 3 の参照値は23/23。PDF の文字数比・外観は現行の検証結果も確認する。
6. 同じジョブの **再実行** では、検証済み OCR と有効な校正キャッシュが使われ、既存の補正 PDF が上書きされないことを確認する。元の PDF の SHA-256 を再度照合する。

```powershell
if ((Get-FileHash -LiteralPath $Pdf).Hash -ine $Original) { throw 'Original PDF changed' }
```

## 3. 排他と中断・復旧を確認する

別名コピーをアップロードするか、既存のジョブを再実行して試験する。

- **排他**。ジョブの稼働中または LM Studio 待ちの間に別のブラウザータブを開く。新規実行と GPU 確認が利用できないことを確認する。並行リクエストが発生してもサーバーは HTTP 409 を返す。
- **中断と再開**。OCR 中または Stage 1・2 の処理中に **中断** を押す。履歴が「中断」になり、子プロセスが残っていないことを確認する。**再実行** で有効なチェックポイントのみを使い、LM Studio 待ちでの **再開** が機能することを確認する。Stage 3 では検証と保存の完了後に中断する。
- **サーバー再起動**。ジョブを LM Studio 待ちにしたまま、サーバーの PowerShell で Ctrl+C を押す。同じ `& $Gui --port 7861` で起動して画面を再読込する。既存ジョブの状態が「LM Studio 待ち」のまま表示され、GPU の排他と **再開** が機能することを確認する。
- **ワーカー異常終了**。検証用ジョブで実際のワーカーだけを終了して、履歴が「失敗」になること、GPU ロックが解放され、同じジョブの **再実行** が可能になることを確認する。次のコマンドは稼働中の GUI ジョブに一致するワーカーが1つの場合だけ終了する。

```powershell
$Uri = 'http://127.0.0.1:7861'
$Active = @(Invoke-RestMethod "$Uri/api/jobs" | Where-Object { $_.status -notin @('completed', 'partial', 'failed', 'cancelled') })
if ($Active.Count -ne 1) { throw 'Expected exactly one active GUI job' }
$Id = $Active[0].id
$Worker = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object {
    $_.CommandLine -match '\\WEBUI\\worker\.py(?:[" ]|$)' -and
    $_.CommandLine -notmatch '\\PIPELINE\\windows_cui_runtime\.py' -and
    $_.CommandLine.Contains($Id)
})
if ($Worker.Count -ne 1) { throw 'Expected exactly one matching GUI worker' }
Stop-Process -Id $Worker[0].ProcessId
```

再実行ボタンを押す前に失敗表示とロック解放を確認する。専用の Windows テストは、ワーカーまたは監視プロセスが異常終了した場合に子プロセスが回収されることも検証する。

```powershell
& $Py -X utf8 -m unittest discover -s tests -p test_windows_webui.py -v
& $Py -X utf8 -m unittest discover -s tests -p test_pdfium_v5.py -v
```

GPU 非表示時の試験は、稼働中のジョブがない状態で別の PowerShell からサーバーを起動する。ブラウザーで `http://127.0.0.1:7862/` を開き **GPU・動作環境を確認** を行う。CUDA の診断が失敗として記録され、成功表示や OCR 成果物が生成されないことを確認する。

```powershell
$OldDevices = $env:CUDA_VISIBLE_DEVICES
try {
    $env:CUDA_VISIBLE_DEVICES = '-1'
    & $Gui --port 7862
} finally {
    $env:CUDA_VISIBLE_DEVICES = $OldDevices
}
```

## 実装と Linux の回帰結果

- 既存の HTML、CSS、JavaScript と画面の操作フローを維持。CUI と同じパイプライン、CUDA 初期化、日本語フォント確認、PDF 検証を使う。Windows のサーバーではワーカーを監視する独立プロセスと Job Object を使い、GPU ロックには子プロセスに継承できる排他ファイルハンドルを使用する。
- Windows の履歴 JSON を共有読取りにし、置換が一時的に競合した場合は短時間だけ再試行する。日本語ログは UTF-8 を使い、静的ファイルの MIME タイプは OS の設定に依存しない。Windows に固有の予約名・ADS・ジャンクションを生成先の検査対象とした。
- Linux の HTTP 経由で日本語名のアップロード、GPU 排他、取消・再実行・再開、サーバー再起動後の継続、PDF ダウンロードを確認した。Linux 上の保存応答を使った回帰試験では、補正 JSON／TXT／PDF のハッシュが基準と一致した。校正行23/23、全行376/376を検索でき、全20ページの描画差分率は0.0だった。
- Linux のユニットテストは67件成功、Windows 専用6件はスキップ。GPU 非表示時の GUI 診断は失敗として記録され、成果物は生成されなかった。この工程の Linux 試験では GPU が見えなかったため、新規 CUDA OCR は再実行していない。
- Windows の venv リダイレクターを経由せず、仮想環境を維持した実インタープリターを管理する。[CPython の venv](https://docs.python.org/3.12/library/venv.html)・[Windows のハンドル継承](https://learn.microsoft.com/en-us/windows/win32/procthread/inheritance)・[Windows のファイル共有](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)・[Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)

## Windows 11 実機結果

ユーザーが Windows 11（QEMU、GPU パススルー）で STEP 4 を検証した。

- GUI 起動、GPU 診断、UTF-8 のログ表示、および Windows 専用テスト11件の成功を確認した。
- LM Studio を使った実処理で、初期 OCR から校正、検索可能 PDF 生成まで完了した。キャッシュ再利用、二重起動防止、中断と再実行も成功した。
- サーバー再起動およびワーカー強制終了から復旧した。CUDA 異常時は安全に停止し、CUDA の復元後は正常に実行できた。
- 保存応答を使った OS 間の完全一致検証は STEP 6 で行う。

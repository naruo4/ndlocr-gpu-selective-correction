# STEP 5 Windows 11 x64 ポータブル版

## 展開して起動する

ZIP をエクスプローラーでローカルの書き込み可能なフォルダーにすべて展開し、`run_gui.bat` を開きます。Web GUI が起動すると、既定のブラウザーで `http://127.0.0.1:7861/` が開きます。ブラウザーが自動で開かないときは、起動ウィンドウに出る URL を開いてください。別ポートが必要なら `run_gui.bat --port 7862` を使えます。

実行環境には Python 3.12.10 x64、ONNX Runtime GPU 1.26.0、CUDA 12・cuDNN 9 の推論 DLL、VC++ ランタイム、PDFium、日本語フォント、NDLOCR-Lite と4モデルを同梱します。Windows 11 x64、対応する NVIDIA GPU とドライバーを使用してください。校正時は LM Studio を別途起動し、画像入力対応モデルをロードしてローカル API を有効にします。実行に Python、Git、CUDA Toolkit、VC++ インストーラー、管理者権限、システム PATH や PowerShell 実行ポリシーの変更は不要です。

GUI の作業履歴は展開先の `.webui`、既定の成果物は `OUTPUT` に作られます。CUI も同じコードを使い、`run_cui.bat` から実行できます。CUI の設定を保存する場合は `PIPELINE/pipeline_config.windows.toml.example` を同じフォルダーの `pipeline_config.windows.toml` にコピーします。CUI は起動元のカレントディレクトリを保持するため、相対 PDF パスは呼び出した場所を基準に指定できます。

## ビルド担当者向け

Python 3.12 と Git がある Linux x64 または Windows 11 x64 でビルドできます。GitHub、Python.org、PyPI から固定入力を取得するため、最初のビルドではネットワークと、入力・ステージング・ZIP 用の十分な空き容量を確保します。

1. `feature/windows-native` のビルド対象コミットをチェックアウトします。アプリ本体と依存ロックはそのコミットから取得します。作業ツリー内の設定や実行結果は収録対象外です。
2. 再配布権を持つビルド担当者は、Visual Studio 2022 の固定した MSVC ツールセットから `VC\Redist\MSVC\<version>\x64\Microsoft.VC143.CRT` を用意します。ビルダーは x64 の CRT DLL を `python\` に配置します。ビルドに使う CRT ディレクトリとバージョンを保管してください。[Microsoft の再配布条件](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files)・[Visual Studio 2022 の REDIST 一覧](https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution)
3. 次の例では、固定入力を `OUTPUT/step5/inputs` に保存します。CRT のパスは手元のディレクトリに置き換えます。

```powershell
git clone --branch feature/windows-native --single-branch https://github.com/naruo4/ndlocr-gpu-selective-correction.git
Set-Location .\ndlocr-gpu-selective-correction
$Crt = 'D:\BuildInputs\VC143\x64\Microsoft.VC143.CRT'
py -3.12 scripts/build_windows_portable.py --crt-dir $Crt --output OUTPUT/step5/NDLOCR-Windows-x64.zip
if ($LASTEXITCODE -ne 0) { throw 'Portable build failed' }
Get-FileHash -Algorithm SHA256 -LiteralPath .\OUTPUT\step5\NDLOCR-Windows-x64.zip
```

Linux では `py -3.12` を `python3.12` に置き換え、CRT のパスに Linux から読めるディレクトリを指定します。ビルドツールは Python 標準ライブラリと Git を使用します。処理エンジンは固定コミットを一時領域に展開し、既存セットアップと同じパッチ前後の Git ハッシュ照合および4モデルの SHA-256 照合を行います。配布物の Python は [CPython の Windows embeddable package](https://docs.python.org/3.12/using/windows.html#the-embeddable-package) を利用し、展開物の中だけをモジュール検索の対象にします。

入力の再取得を避けるには、最初のビルドで使った `--input-cache` と、固定コミットを含むローカルの上流 Git リポジトリを保管します。同じコミット、同じ CRT 一式、同じ Python/zlib でビルドすると、連番や現在時刻を含まない ZIP を再生成できます。使用した Python/zlib は `python -c "import sys,zlib; print(sys.version,zlib.ZLIB_RUNTIME_VERSION)"` で記録できます。ZIP 内の `BUILD-MANIFEST.json` にアプリとエンジンのコミット、固定入力と CRT DLL の SHA-256 が含まれます。出力先には新しいファイル名を指定してください。

```powershell
$Engine = 'D:\BuildInputs\ndlocr-lite'
py -3.12 scripts/build_windows_portable.py --offline --input-cache OUTPUT/step5/inputs --engine-repo $Engine --crt-dir $Crt --output OUTPUT/step5/NDLOCR-Windows-x64-rebuild.zip
if ($LASTEXITCODE -ne 0) { throw 'Offline rebuild failed' }
```

## ライセンス

`THIRD_PARTY_NOTICES.md`、NDLOCR-Lite の `.engine/ndlocr-lite/LICENCE*`、`licenses/` 内の DINOv3 ライセンスと Noto Sans CJK JP の OFL、`python/LICENSE.txt`、各 wheel のライセンス情報を配布物に保持します。CUDA・cuDNN はアプリが使用する DLL とライセンスを収録します。配布担当者は同梱ファイルを再配布できる条件と、アプリ・配布物に適用する配布条件を確認してください。[CUDA 12.9 Toolkit EULA](https://docs.nvidia.com/cuda/archive/12.9.2/eula/index.html)・[cuDNN SLA](https://docs.nvidia.com/cudnn/reference/eula/)・[DINOv3 License](https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md)・[Noto Sans CJK 2.004](https://github.com/notofonts/noto-cjk/releases/tag/Sans2.004)

## Windows 実機での検証

Python、Git、CUDA Toolkit を入れていない Windows 11 x64 の検証用環境に、ビルド済み ZIP をコピーします。NVIDIA ドライバーと LM Studio は導入済みとします。展開先には日本語と空白を含め、標準ユーザーの PowerShell を使います。

```powershell
$Zip = "$env:USERPROFILE\Downloads\NDLOCR-Windows-x64.zip"
$TestDir = Join-Path $env:USERPROFILE ('NDLOCR 実機検証 ' + (Get-Date -Format yyyyMMdd-HHmmss))
Expand-Archive -LiteralPath $Zip -DestinationPath $TestDir
Set-Location (Join-Path $TestDir 'NDLOCR-Windows-x64')
$env:Path = "$env:SystemRoot\System32;$env:SystemRoot"
& .\run_cui.bat --check
if ($LASTEXITCODE -ne 0) { throw 'Portable CUDA check failed' }
& .\run_gui.bat
```

1. **GPU 診断**。CUI と GUI の両方で4モデルの CUDA 初期化を確認します。GUI では **GPU・動作環境を確認** を実行し、日本語ログが正常に表示されることを確認します。
2. **新規 PDF を処理**。新しく展開した環境で、日本語名のテキスト入りスキャン PDF をアップロードします。OCR の新規実行と進捗表示を確認します。LM Studio 待ちで `nvidia-smi` に OCR プロセスが残っていないことを確認し、LM Studio の画像対応モデルをロードして **再開** します。
3. **成果物と復旧**。補正 PDF が取得でき、検索・コピーできることを確認します。再実行でチェックポイントが再利用され、既存の成果物が保護されることを確認します。排他、中断、サーバー再起動、ワーカー異常終了からの復旧は [STEP 4 の手順](windows-native-step4.md) を使い、GUI は `run_gui.bat`、Python は同梱の `python\python.exe -I -X utf8` に読み替えます。
4. **CUDA 安全停止**。GUI を停止し、実行中のジョブがない状態で下のコマンドを実行します。非表示時は終了コードが非ゼロになり、OCR や校正の成功成果物が生成されないことを確認します。環境変数を戻した後、同じコマンドの CUDA 診断が成功することを確認します。

```powershell
$Previous = $env:CUDA_VISIBLE_DEVICES
try {
    $env:CUDA_VISIBLE_DEVICES = '-1'
    & .\run_cui.bat --check
    if ($LASTEXITCODE -eq 0) { throw 'CUDA failure was reported as success' }
} finally {
    $env:CUDA_VISIBLE_DEVICES = $Previous
}
& .\run_cui.bat --check
if ($LASTEXITCODE -ne 0) { throw 'CUDA did not recover' }
```

ポータブル版の Windows 実機確認はこれらの試験で記録します。配布元からの完成 ZIP のダウンロード確認と OS 間の完全一致検証は STEP 6 で行います。

## STEP 5 Windows 実機結果

ユーザーが Windows 11 で、Microsoft VC++ ランタイム x64 14.52.37029 を収録した `2e58052` の実機検証 ZIP を確認した。日本語と空白を含むパスへ展開し、同梱 Python から起動できた。PATH を制限した環境で4モデルの CUDA 初期化に成功し、GUI で新規 OCR、LM Studio 校正、PDF 生成まで完了した。GPU を非表示にすると終了コード1で停止し、環境変数を戻した後は CUDA 初期化が成功した。

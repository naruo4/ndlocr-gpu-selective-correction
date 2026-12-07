# Windows 11 ポータブル版の導入

NVIDIA GPU を搭載した Windows 11 x64 向けです。CUDA 12.8 以降の CUDA 12 系に対応する NVIDIA ドライバーと、画像入力に対応したモデルを使える LM Studio を用意してください。Python、Git、WSL、CUDA Toolkit、VC++ ランタイムの別途インストールは不要です。

## ダウンロードと展開

1. [GitHub Releases](https://github.com/naruo4/ndlocr-gpu-selective-correction/releases) の公開済みリリースで `Assets` を開き、`NDLOCR-Windows-x64.zip` と `SHA256SUMS.txt` を取得します。Windows 用 ZIP は約 2.1 GB です。展開後は別途作業・出力用の空き容量が必要です。
2. PowerShell で ZIP のハッシュを確認します。`SHA256SUMS.txt` に記載された値と一致したら展開します。

   ```powershell
   Get-FileHash -LiteralPath "$env:USERPROFILE\Downloads\NDLOCR-Windows-x64.zip" -Algorithm SHA256
   ```

3. エクスプローラーの **すべて展開** で、標準ユーザーが書き込めるローカルフォルダーに展開します。展開した `NDLOCR-Windows-x64` フォルダーの `run_gui.bat` を開きます。既定の URL は `http://127.0.0.1:7861/` です。ブラウザーが自動で開かない場合は、起動ウィンドウに表示された URL を開きます。

検証中の ZIP を直接受け取った場合は、同じ手順で展開できます。その ZIP に添付された SHA-256 を使って照合してください。

## 最初の PDF を処理する

1. GUI の **GPU・動作環境を確認** で4モデルの CUDA 初期化を確認します。次に PDF を追加し、校正 API が LM Studio のローカル設定になっていることを確認して実行します。
2. **LM Studio 待ち** になったら、LM Studio で画像対応モデルを1つロードし、ローカルサーバーを起動します。既定の接続先は `http://127.0.0.1:1234/v1` です。GUI で **再開** します。
3. 完了後、画面から補正 PDF、TXT、JSON を取得できます。既定の保存先は展開先の `OUTPUT` です。途中で止める場合は **中断**、有効なチェックポイントを使って続ける場合は **再実行** を選びます。原本 PDF はそのまま保持されます。

管理者権限、システム PATH、PowerShell 実行ポリシーの変更は不要です。ポートが使用中の場合は PowerShell から `.\run_gui.bat --port 7862` で起動できます。CLI で GPU のみを確認するには `.\run_cui.bat --check` を使います。処理を CLI から実行する場合は、`.\run_cui.bat 'C:\Documents\入力.pdf'` のように PDF を指定します。

[ビルドと詳細検証](windows-native-step5.md) · [最終回帰試験](windows-native-step6.md) · [ライセンスと帰属表示](../THIRD_PARTY_NOTICES.md)

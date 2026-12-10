# 利用方法マニュアル

DJI Osmo Action / Osmo 360 の動画からGPSテレメトリを取り出し、ヨットの航海記録用ダッシュボードオーバレイ・開始地点マップ・周辺ランドマークパノラマを生成するツール群です。

設計判断の経緯や技術的な調査結果は `CLAUDE.md` を参照してください。このドキュメントは実際の使い方のみをまとめたものです。

## 1. セットアップ

### システム依存（Homebrew）

```bash
brew install exiftool ffmpeg cairo pkg-config
```

* `exiftool`: DJI動画からGPSなどのテレメトリを抽出する
* `ffmpeg`: 透明背景動画のエンコード、Osmo 360のデュアル魚眼→パノラマ変換に使用
* `cairo` / `pkg-config`: `pycairo`（描画ライブラリ）のビルドに必要

### Python環境

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## 2. できること

| スクリプト | 何を作るか | 対応機種 |
|---|---|---|
| `scripts/dji-overlay-track` | DJI Studioの編集済みプロジェクトを複製し、カットに同期した計器トラックを挿入 | macOS・Action / Osmo 360 |
| `scripts/render_overlay.py` | 速度/進行方向/位置/時刻を表示する、背景透明のダッシュボードオーバレイ動画 | Action / Osmo 360 共通 |
| `scripts/generate_start_map.py` | 動画開始地点をOpenSeaMap上にマーカー表示したHD静止画 | Action / Osmo 360 共通 |
| `scripts/generate_landmark_panorama.py` | 開始地点から見える山・観光地にラベルを付けた360度パノラマ静止画 | **Osmo 360のみ** |
| `scripts/earth_studio_to_geotiff.py` | Google Earth Studioの静止画をWGS 84 GeoTIFFへ変換 | 共通 |
| `scripts/render_geotiff_track.py` | GeoTIFF(地図/空撮画像)上に現在位置・進行方向を赤い矢印でマークした動画を生成 | Action / Osmo 360 共通 |

いずれも**動画への焼き込みはせず、別ファイルとして出力**します。動画編集ソフト側で元動画と合成してください（ダッシュボードオーバレイはアルファチャンネル付きのProRes 4444なので、透明部分を保持したまま重ねられます）。

## 3. ダッシュボードオーバレイ動画

単一ファイル処理:

```bash
python3 scripts/render_overlay.py <設定ファイル> --video <元動画> --output <出力先.mov>

# 例（サンプルデータで試す場合）
python3 scripts/render_overlay.py \
  config.example.yaml \
  --video sample_video/DJI_20260610130037_0073_D.MP4 \
  --output output/overlay_sample.mov
```

ディレクトリ一括処理（`--input-dir`内の動画ファイル(`.mp4`/`.mov`/`.osv`)をすべて処理し、`--output-dir`に出力する）:

```bash
python3 scripts/render_overlay.py <設定ファイル> --input-dir <入力ディレクトリ> --output-dir <出力ディレクトリ>
```

* 一括処理時のファイル名は `<元のファイル名>_overlay_<動画開始時のGPS日時(例: 20260609T190034)>.mov`
* 出力解像度・フレームレートは元動画に自動的に合わせる（`config.yaml`の`video.output.resolution/fps`で上書き可能）
* `--smoothing-seconds`（デフォルト2.0秒）: 速度の移動平均の窓幅。ヨットの波揺れ・GPSノイズが気になる場合は大きくする
* `--heading-smoothing-seconds`（デフォルト5.0秒）: 進行方向の移動平均の窓幅。進行方向は急に変わるものではないため速度より長め
* `--gpx <GPXファイル>`: 位置・進行方向・速度・日時のウィジェット表示を、動画本体のGPSより優先度1でこのGPXの値に差し替える。より高精度・広範囲(動画の前後を含む)な航海記録(例: 別デバイスでロギングした1日分のGPX)がある場合に指定する。GPXの記録範囲外(時刻がGPXの先頭trkptより前 or 末尾trkptより後)でマッピングできないフレームは、従来通り動画本体のテレメトリにフォールバックする
* 表示するウィジェットや位置・サイズは設定ファイル（後述）で変更できる

### DJI Studioのタイムラインに計器トラックを追加する（macOS）

コマンド `scripts/dji-overlay-track` は、主映像トラックが使っている素材を抽出し、
上記の `render_overlay.py` で透過MOVを生成します。複製側の上段トラックに、
各カットの開始・終了位置と元素材のトリミングを反映します。元プロジェクトは引き続き編集できます。

#### 準備

1. セクション1の手順で仮想環境を有効にし、リポジトリのルートで作業します。
2. 元動画のドライブを接続します。macOSのブックマーク作成に使うSwiftは `swift --version` で確認できます。
3. DJI Studioで編集を保存します。`--register` を使うときは、アプリを⌘Qで終了します。

#### DAY17の例（航海GPXあり）

以下の `13` はこの例のプロジェクト番号です。手元の番号とGPXのパスに置き換えてください。
入力にはプロジェクトフォルダ、その直下の `proj.db`、現行世代の `draft.json` のいずれかを指定できます。

```bash
project="$HOME/Library/Application Support/DJI Studio/project/13/proj.db"
scripts/dji-overlay-track "$project" \
  --gpx "/Volumes/Video/DAY17_niigata to kashiwazaki.gpx" \
  --config overlay_config.yaml \
  --out "$HOME/Movies/DAY17-telemetry" \
  --register --name "DAY17 航海計器" && open -a "DJI Studio"
```

終了後、ホームの「DAY17 航海計器」を開きます。`--out` に作られる `project/` が編集用コピー、
`media/` がタイムラインから参照される透過MOVです。編集中はMOVを同じ場所に保管してください。

#### 動画内GPSだけを使う例

```bash
scripts/dji-overlay-track "$project" --out "$HOME/Movies/DAY17-camera-gps"
```

`--gpx` を省くと動画内のGPSを使います。使えるGPSがないカットは計器が空き、処理を続けます。
`--config` の既定は同梱の `overlay_config.yaml`（船速kt、進行方向、JST日時）です。
別の設定は `--config ../overlay_config.yaml` のように指定します。
`--out` は新規フォルダを指定してください。省略時は作業ディレクトリの `DJI-<プロジェクト番号>-telemetry` です。

`--register` を省いた場合や、描画後の登録だけを再実行する場合は、DJI Studioを終了し、次を実行します。

```bash
python3 scripts/register_dji_copy.py "$HOME/Movies/DAY17-camera-gps/project" --name "DAY17 カメラGPS" && open -a "DJI Studio"
```

**対応範囲**　Mac版DJI Studio 1.2.41の現行プロジェクト形式・等速クリップで確認しています。
旧形式はDJI Studioで開き、現行形式で保存してから指定してください。既存の計器トラックを検出した場合は、
計器を追加する前のプロジェクトを入力にします。全オプションは `scripts/dji-overlay-track --help` で確認できます。

## 4. 開始地点マップ画像

```bash
python3 scripts/generate_start_map.py --video <元動画> --config <設定ファイル> <出力先.png>

# 例
python3 scripts/generate_start_map.py \
  --video sample_video/DJI_20260610130037_0073_D.MP4 \
  --config config.example.yaml \
  output/start_position_map.png
```

* `--video`の代わりに`--lat`/`--lon`で緯度経度を直接指定することも可能
* `--zoom`（デフォルト13）: 地図の縮尺。港内など詳細に見せたい場合は数値を上げる
* 解像度は設定ファイルの`outputs.start_position_map.resolution`（`hd`=1280x720 / `full_hd`=1920x1080）
* 地図ソースは現状**OpenSeaMapのみ実装**（`openstreetmap`/`gsi`は未実装でエラー終了する）
* OpenStreetMap/OpenSeaMapのタイルサーバ利用規約に配慮し、動画1本につき1回のみ実行することを想定している（連続実行や大量生成には向かない）

## 5. 周辺ランドマークパノラマ（Osmo 360専用）

```bash
python3 scripts/generate_landmark_panorama.py <Osmo 360のOSVファイル> <出力先.png>

# 例
python3 scripts/generate_landmark_panorama.py \
  sample_video/CAM_20260610071814_0002_D.OSV \
  output/landmarks_panorama.png
```

* Osmo Actionの動画（デュアル魚眼ストリームを持たない）を渡すとエラーになる
* `--heading-deg`: カメラ正面の絶対方位（北=0度、東=90度…）を手動指定できる。**強く推奨**（下記の制限事項を参照）
* 出力は指定したファイル名で4つ生成される（動画編集ソフト側で自由に重ねられるよう、写真とラベルを分けている）
  * `<出力先>`: 写真にラベルを合成した確認用の画像
  * `<出力先の拡張子前>_photo.png`: ラベル無しの360度パノラマ写真のみ
  * `<出力先の拡張子前>_labels.png`: **ラベルのみの透明背景画像**（例: `landmarks_panorama.png`を指定すると`landmarks_panorama_labels.png`が作られる）
  * `<出力先の拡張子前>_map.png`: **通常の2D地図（北が上）にランドマークをプロットした画像**。パノラマ版と違いカメラの絶対方位に依存しないため、方位が推定できない場合でも正確な位置関係を確認できる

### 重要な制限事項

DJIのメタデータにはカメラが向いている絶対方位（コンパス）情報が含まれていません。そのため:

* 何も指定しないと、GPSの進行方向（動いている区間の移動方位）を「カメラ正面」の代用として自動推定します
* **停泊中など船が動いていない場面では進行方向が推定できず、北(0度)に自動フォールバックし警告を出します。** この場合、パノラマ上のラベル位置は実際の見た目とズレている可能性が高いです
* 出航後で実際にどちらを向いていたか分かっている場合は、`--heading-deg`で正しい値を指定してください

## 6. 設定ファイル（`config.example.yaml`）

コピーして使うことを想定しています。

```bash
cp config.example.yaml my_config.yaml
```

* `widgets`: 表示するウィジェットのリスト。各項目の`enabled`でON/OFF、`position`/`size`は出力動画の幅・高さに対する相対%で指定（解像度が変わってもレイアウトが崩れない）
* `outputs.start_position_map`: 開始地点マップ画像の設定（地図ソース・解像度）
* 中身の詳しい意味はファイル内のコメントを参照

## 7. Google Earth Studio画像をGeoTIFFへ変換

Earth Studioで真俯瞰画像（Camera Tilt=0）を書き出します。北向きでなくても、
画像上方向の方位を指定すれば回転を保持したGeoTIFFを生成できます。
レンダー時のAdvanced Settingsで**3D Tracking DataをJSON形式でも出力**してください。
コマンドが対象フレームのカメラ位置・高度・FOVと画像サイズから範囲を自動計算します。

```bash
python3 scripts/earth_studio_to_geotiff.py \
  earth_studio_export_000.png output/earth_studio_export.tif \
  --metadata earth_studio_export.json
```

* 連番画像の末尾（例: `_000`）から`cameraFrames`の番号を自動判定する。判定できない場合は`--frame 0`のように指定する
* FOVがJSONにない場合はEarth Studio既定の垂直FOV 20°を使用する。変更していた場合は`--fov-deg`で指定する
* 北向き以外は`--heading-deg`で画像上方向の方位を北=0°、東=90°の時計回りで指定する。JSONに`heading`/`pan`が直接あれば自動取得する
* 画角内にTrack Pointがあれば、その標高を地表高度として使う。なければ海抜0mとし、必要なら`--ground-altitude`で上書きする
* 特殊な場合は従来どおり`--bounds WEST SOUTH EAST NORTH`で範囲を直接指定できる

出力はEPSG:4326、PixelIsAreaとして地理参照され、QGISなどで読み込めます。
既存ファイルを置き換える場合は`--overwrite`を付けます。

北向き以外の例（画像上方向が北東方向）:

```bash
python3 scripts/earth_studio_to_geotiff.py \
  earth_studio_export_000.png output/earth_studio_export.tif \
  --metadata earth_studio_export.json --heading-deg 45
```

> このコマンドは真俯瞰画像に限定した平面近似です。方位回転には対応しますが、
> 傾いたカメラ、起伏の大きな地形や地球曲率による変形をオルソ補正するものではありません。

## 8. GeoTIFF上に現在位置・進行方向をマークした動画

GeoTIFF(地図や空撮画像。`scripts/earth_studio_to_geotiff.py`で作ったものなど、EPSG:4326のもの)を
背景に、GPSテレメトリから求めた現在位置と進行方向を赤い矢印でマークした動画(.mp4)を作ります。
ダッシュボードオーバレイと違い背景が地図画像そのものなので、透明ではない単体の動画として出力します。

```bash
python3 scripts/render_geotiff_track.py <GeoTIFF> --video <元動画> --output <出力先.mp4>

# 例
python3 scripts/render_geotiff_track.py \
  output/earth_studio_export.tif \
  --video sample_video/DJI_20260610130037_0073_D.MP4 \
  --output output/geotiff_track.mp4
```

* GeoTIFFが北向き(ModelPixelScale+ModelTiepoint)でも、`earth_studio_to_geotiff.py --heading-deg`で
  回転させたもの(ModelTransformation)でも対応。矢印は画像の回転を考慮して正しい向きに回転する
* `--smoothing-seconds`/`--heading-smoothing-seconds`: ダッシュボードオーバレイと同じ移動平均の窓幅指定(デフォルトも同じ)
* `--arrow-size-pct`(デフォルト4): 矢印の大きさ。GeoTIFFの短辺に対する%で指定
* GPS軌跡がGeoTIFFの範囲外に出るフレームは矢印を描画せず警告のみ出す(全フレームが範囲外ならエラー終了)
* 描画は1秒に1枚(GPSの更新頻度に合わせているのはダッシュボードオーバレイと同じ理由)。ただし1fpsの動画はPremiere Proで途中以降が読み込めないため、出力は同じ絵を複製した10fps(キーフレームは10秒ごと)

`--video`/`--output`の代わりに`--input-dir`/`--output-dir`を指定すると、ディレクトリ内の動画ファイル
(`.mp4`/`.mov`/`.osv`)をすべて**同じGeoTIFF**を背景として一括処理します(ダッシュボードオーバレイの
一括処理と同じ方式)。出力ファイル名は`<元のファイル名>_geotiff_track_<動画開始時のGPS日時、JST>.mp4`。
1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示します。

```bash
python3 scripts/render_geotiff_track.py output/earth_studio_export.tif \
  --input-dir sample_video --output-dir output/geotiff_tracks
```

## 9. 動作確認・既知の粗さ

このリポジトリのスクリプト・設定は`sample_video/`内の実サンプル（Osmo Action 5 Pro / Osmo 360）で動作確認済みです。あくまでサンプル実装のため、以下の点は未調整・未実装です（詳細は`CLAUDE.md`の「未決定事項」参照）。

* ダッシュボードの`position`/`datetime`ウィジェットは2行テキストに対してパネル高さがやや小さく、見切れ気味
* 周辺ランドマークパノラマのラベルが密集する場所では、重なり回避が簡易的（行をずらすだけ）
* カメラ絶対方位の恒久的なキャリブレーション手段は未実装（現状は手動指定 or GPS進行方向の推定のみ）

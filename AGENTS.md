# AGENTS.md

DJI社のビデオに含まれるGPS情報をもとに動画に情報を追加するプロジェクトです

## 機能

* ビデオからGPSなどのメタ情報を取り出す
* オーバレイするダッシュボード動画を作る
* オーバレイする内容は設定可能とする
* 位置情報から山や建物など目立つものをピックアップし周りに何が見えるか？の画像を作る

## 対象機種

* DJI Osmo Action シリーズ（`sample_video/`のサンプルはOsmo Action 5 Pro）
* DJI Osmo 360

## 技術スタック

* Python

## メタデータ抽出方式（調査・検証済み）

DJIのOsmo Action/Osmo 360は、GPS等のテレメトリをSRT字幕ではなく、動画コンテナ内の`djmd`という data track に **Protobufバイナリ形式** で埋め込んでいる（スキーマは非公開）。

* Action: スキーマ名 `dvtm_ac204.proto`
* Osmo 360: スキーマ名 `dvtm_oq101.proto`（djmdストリームが前後レンズ分2本あるが、値は重複しているため片方のみ読めばよい）

自前でProtobufをリバースエンジニアリングせず、**ExifTool**（外部ツール、両スキーマを公式サポート）を採用する方針で決定。

* インストール: `brew install exiftool`
* 呼び出し方: Pythonから`subprocess`で `exiftool -ee -j -n <file>` を実行し、JSON出力をパースする
* 取得可能: `GPSLatitude` / `GPSLongitude` / `GPSAltitude` (or `AbsoluteAltitude`) / `GPSDateTime` / `ISO` / `ShutterSpeed` など、フレーム単位（`[DocN]`グループ）で取得できる
* 検証: 両サンプルファイルで実際にGPS抽出に成功。ExifTool単体で両機種をカバーできるため、機種ごとに別パーサーを用意する必要はない

## ダッシュボード映像の作り方（決定・実装済み）

Adobe After Effectsは使わず、Pythonコードでオーバレイを生成する。オーバレイは**背景透明な動画(ProRes 4444)として単体出力**し、実際の合成は動画編集ソフト側で行う（このプロジェクトでは動画への焼き込みはしない）。

* 描画ライブラリ: **pycairo**。Pillow/OpenCVとのベンチマーク（1920x1080 RGBA、ゲージ円弧+針+テキスト+半透明パネル相当の描画をそれぞれ200回)の結果、pycairoが最速（0.47ms/frame、Pillowの約4倍・OpenCVの約5倍）。加えてOpenCVはTrueTypeフォント非対応という弱点もあり不採用
* 出力形式: `ffmpeg`に生のBGRAフレームをパイプし、`prores_ks`で`yuva444p10le`（アルファ付きProRes 4444）の`.mov`にエンコード。cairoのARGB32はプリマルチプライ済みアルファのため、書き出し前にストレートアルファへ変換している（そうしないと半透明の縁が暗く滲む）
* 実装: `scripts/telemetry.py`（exiftoolでのGPS抽出＋速度/方位算出＋平滑化）、`scripts/render_overlay.py`（pycairo描画＋ffmpegエンコード）。単一ファイル処理(`--video`/`--output`)に加え、ディレクトリ一括処理(`--input-dir`/`--output-dir`、対象拡張子`.mp4`/`.mov`/`.osv`)にも対応。一括処理時の出力ファイル名は`<元のファイル名>_overlay_<動画開始時のGPS日時、JST>.mov`（1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示）。出力動画のFPSは**1固定**（GPSの値は概ね1秒に1回しか更新されないため、動画本来のフレームレートで描画する必要がなく、テレメトリを1秒ごとに間引いてから描画している）
* 解像度: `video.output.resolution`が未指定の場合、通常動画は入力動画と同じ解像度を使うが、**Osmo 360(`.osv`)は魚眼ストリームが正方形で入力解像度をそのまま使うと不適切なアスペクト比になるため、既定で4K(3840x2160)にオーバライドする**（`scripts/render_overlay.py`の`RESOLUTION_360`）
* 時刻表示: `datetime`ウィジェットの画面表示・一括処理時の出力ファイル名とも**JSTに変換してから使用する**（`scripts/render_overlay.py`の`gps_datetime_to_jst`）。**既知の不具合**: DJIのGPSDateTimeは名目上UTCのはずだが、サンプル2本(Osmo Action/Osmo 360の両方)をQuickTimeの`CreateDate`(コンテナ標準でUTC)およびファイル名(DJIの慣例でローカル/JST時刻)と突き合わせたところ、実際には真のUTCから9時間遅れた値(＝正しいJSTから18時間遅れた値)になっていることを確認した(カメラ側のタイムゾーン処理の不具合とみられる)。そのため単純なUTC+9ではなく、**+18時間で補正**してからJSTの壁時計時刻として扱っている（`GPS_DATETIME_TO_JST_CORRECTION_HOURS`）
* サンプル動画: `output/overlay_sample.mov`（`sample_video/DJI_..._0073_D.MP4` + `config.example.yaml` から生成）
* 既知の未調整点（今後の課題）: `position`/`datetime`ウィジェットのパネル高さが2行テキストに対して小さく見切れ気味、コンパスの方位数値ラベルがやや視認しにくい → `config.example.yaml`のサイズ調整やパネルデザインの改善余地あり

## オーバレイ設定（決定）

* 設定ファイル形式: **YAML**（サンプル: `config.example.yaml`）
* 設定できる粒度: 各ウィジェットの表示ON/OFFに加えて、**位置・サイズも設定ファイルで調整可能**にする（色・フォント等の見た目まではスコープ外）
* 位置・サイズの座標系: 出力動画の幅/高さに対する**相対%指定**（解像度が変わってもレイアウトが崩れないようにするため）
* ウィジェット構成はリスト形式（`type` / `enabled` / `position` / `size` + ウィジェット固有パラメータ）。現在のウィジェット: `speed` / `heading` / `position` / `datetime` / `camera_info`（今後増減しうる）。`altitude`は海上利用で不要なため廃止済み
* 進行方向(`heading`)ウィジェットの針は、矢羽根型の三角形(先端+燕尾の切り込み)が方位に合わせて回転するデザイン。色は「いろは Vivid」を意識した鮮やかな赤(`#E6142B`、`scripts/render_overlay.py`の`HEADING_ARROW_COLOR`)

## ダッシュボードの用途・内容（決定・実装済み）

用途はヨットの航海記録。詳細な検討経緯は `dashboard_requirements.md` を参照。

* 速度: ノット(kt)で表示。DJIメタデータにGPS速度の直接フィールドは無いため、連続するGPS点間のハーバサイン距離÷時間から算出（m/s→ノットは×1.94384、`scripts/telemetry.py`）
* 進行方向: 連続するGPS点間の方位角（initial bearing）から算出。同様にメタデータには無い
* 位置情報（緯度経度）: 表示する
* 速度・進行方向とも、ヨットの波揺れ・GPS測位ノイズ対策として**移動平均で平滑化**。速度はデフォルト窓幅2秒(`--smoothing-seconds`引数で変更可)、進行方向は急に変わるものではないためより長いデフォルト窓幅5秒(`--heading-smoothing-seconds`引数で変更可)。進行方向は0-360度で循環するため、単純平均ではなく単位ベクトル(cos, sin)に変換してから平均する循環平均を使用（そうしないと350度と10度の平均が180度になってしまう）。表示は整数度（小数点以下は表示しない）
* 開始地点マップ画像: 動画へのオーバレイではなく**別ファイル（HD解像度の画像）として出力**。動画冒頭時点の位置を1枚のみ生成。地図ソースは**OpenSeaMap**（ヨットの航海記録との相性を考慮）
  * 実装: `scripts/generate_start_map.py`。OpenStreetMapベースタイル + OpenSeaMap海図オーバレイタイルをSlippy Map座標系で合成し、中心にピンマーカーを描画
  * タイルサーバ利用規約に配慮し、連絡先入りUser-Agentを付与、動画1本につき1回のみ取得
  * サンプル出力: `output/start_position_map.png`（積丹町付近、両カメラのサンプルで動作確認済み）
  * 既知の制約: `config.example.yaml`の`outputs.start_position_map.source`が`openstreetmap`/`gsi`の場合は未実装（エラー終了）。ズームレベルは`--zoom`引数（デフォルト13）

## 「周りに何が見えるか」機能（決定・実装済み）

対象は**山 + OSM上の有名な観光地・史跡**（個別の建物形状の視認判定は3D都市データが必要で対象外）。詳細な検討経緯は `visible_landmarks_requirements.md` を参照。**Osmo 360専用**（360度映像が必要なため、Osmo Actionは非対応）。

* データソース: 山岳は OpenStreetMap Overpass API（`natural=peak`）、ランドマークは`wikidata`/`wikipedia`タグ付きの`tourism=attraction/viewpoint`・`historic=*`（「有名」の判定はこのタグの有無をプロキシとして使用。有名なものを優先し、標高の下限は設けない。最大30件）
* 視認判定: 簡易版（地球曲率＋対象の標高から理論上の視認可能距離を計算するだけで、途中の地形遮蔽は考慮しない）。海上のヨットは手前を遮る地形が少ないため実用上妥当と判断
* 出力: 動画開始地点で360度パノラマ静止画を1枚生成し、ラベルを重ねて別ファイル出力（動画へのオーバレイはしない）
* パノラマ生成: `ffmpeg`の`v360`フィルタでデュアル魚眼(2本のHEVCストリーム)をequirectangularに変換（`ih_fov`/`iv_fov`は公称値が非公開のため実サンプルで自然に見えた190度を暫定採用）
* 実装: `scripts/landmarks.py`（Overpass検索・視認判定、公開Overpassインスタンスの一時的な504/429エラーに対して3回までリトライする）、`scripts/generate_landmark_panorama.py`（パノラマ生成・ラベル重ね描き）
* 出力は4ファイル:
  * 合成版(`<name>.png`)、写真のみ(`<name>_photo.png`)、**ラベルのみの透明背景版**(`<name>_labels.png`) — ダッシュボードオーバレイと同様、ラベルレイヤーを動画編集ソフト側で自由に重ねられるようにするため
  * **通常の2D地図(北が上)にランドマークをプロットした版**(`<name>_map.png`) — `scripts/generate_start_map.py`のタイル取得処理を再利用（`build_map_canvas`を共通化）。パノラマ版と違いカメラの絶対方位に依存しないため、方位推定が信頼できない場合（停泊中など）でも正確な位置関係を確認できる。ズームは候補地までの最大距離から自動算出
* サンプル出力: `output/landmarks_panorama*.png`（小樽港のサンプルで実データ検証済み。小樽オルゴール堂、天狗山などの実在する地物が、パノラマ・2D地図の両方で正しい距離・方位/位置に表示された）

### 既知の重大な制約: カメラの絶対方位が不明

DJIのメタデータ（`dvtm_oq101.proto`）には加速度センサーのみで、コンパス/ジャイロヨーなど**カメラが向いている絶対方位の情報が存在しない**（exiftoolの全タグダンプで確認済み）。そのため「パノラマ画像のどのピクセルがどの方位か」を正確には決定できない。

* 代替策: GPSの進行方向（移動している区間の方位角）を「カメラ正面」の推定値として使用（`--heading-deg`で手動指定も可能）
* 停泊中など船が動いていない区間では進行方向が推定できないため、その場合はnorth(0度)を暫定値としてフォールバックし、警告を出力する（サンプルの`landmarks_panorama.png`もこのケースに該当し、ラベルの方位は実際の見た目とズレている可能性がある）
* 今後の改善案: 実際にはカメラの取り付け角度（船の進行方向に対するオフセット）も未知数のため、正確なラベル付けには手動キャリブレーション（既知のランドマークが写っているフレームで補正値を入力する等）が必要

## GeoTIFF上への現在位置・進行方向マーク動画（決定・実装済み）

GeoTIFF（地図・空撮画像）を背景に、GPSテレメトリから求めた現在位置と進行方向を赤い矢印でマークした動画を生成する機能。ダッシュボードオーバレイ(`render_overlay.py`)とは別の専用スクリプトとして実装した（あちらは背景透明で元動画に合成する前提だが、こちらは背景がGeoTIFF画像そのものであり合成対象ではないため、不透明な単体動画として扱うのが自然なため）。

* 実装: `scripts/render_geotiff_track.py`
* 対応GeoTIFF: `earth_studio_to_geotiff.py`と同じくEPSG:4326のみ。GeoTIFFタグを自前で読む（`ModelTransformationTag`＝回転あり、`ModelPixelScale`+`ModelTiepoint`＝北向き、の両方に対応）。GDAL/rasterioは使わずPillowのタグ読み取りのみで完結させている（`earth_studio_to_geotiff.py`の書き込み側と対称）
* 位置変換: GeoTIFFのアフィン変換の逆行列で緯度経度→ピクセル座標を計算
* 進行方向の矢印回転: 北向き以外(回転あり)のGeoTIFFでも正しい向きになるよう、コンパス方位をアフィン変換の線形部分の逆行列で画像上の回転角に変換している（経度1度の実距離が緯度で変わるため、東西成分はcos(緯度)で補正してから変換）
* 矢印の見た目: `render_overlay.py`のコンパス針と同じ矢羽根型デザイン・同じ赤(`HEADING_ARROW_COLOR`)を再利用
* 出力: 背景が不透明のため、他のダッシュボードオーバレイ(ProRes 4444)とは異なり通常のMP4(H.264/yuv420p)。1fps固定（GPS更新頻度に合わせる方針は`render_overlay.py`と同じ）
* GPS軌跡がGeoTIFFの範囲外に出るフレームは矢印を描画せず警告のみ（全フレーム範囲外ならエラー終了）
* ディレクトリ一括処理(`--input-dir`/`--output-dir`)にも対応（`render_overlay.py`と同じ方式）。同じGeoTIFFを背景に、ディレクトリ内の対象拡張子(`.mp4`/`.mov`/`.osv`)の動画をすべて処理する。出力ファイル名は`<元のファイル名>_geotiff_track_<動画開始時のGPS日時、JST>.mp4`（1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示）
* テスト: `tests/test_render_geotiff_track.py`（座標変換・回転角計算の純粋関数のみを対象。`earth_studio_to_geotiff.py`が書き出した回転済み変換行列を読み戻して往復整合性も確認している）

## 未決定事項（TODO）

* ダッシュボードの見た目の微調整（ウィジェットのパネルサイズ・レイアウトの改善）
* カメラ絶対方位の手動キャリブレーション方法（上記制約の恒久対応）
* パノラマのラベル密度が高い場合の重なり回避の改善（現状は簡易な行ずらしのみ）




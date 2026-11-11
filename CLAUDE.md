# CLAUDE.md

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
* **元動画のタイムコードとの同期**（決定・実装済み）: 出力フレームNは常に元動画のN秒目に対応させる必要がある（動画編集ソフトでt=0から重ねる前提のため）。素朴にテレメトリを取得できた順に1fps化すると、GPS未ロックによる先頭欠測や途中の欠測があった場合、出力の先頭フレームがずれて全体がシフトしてしまう不具合があったため、`scripts/telemetry.py`の`resample_to_video_seconds()`で対応: ffprobeで取得した動画本来の尺(`render_overlay.py`の`probe_video()`が返す`duration`)をもとに0秒起点の整数秒インデックスを作り直し、欠測区間は直近の値で埋める(先頭欠測はffill不可のため最初の実測値でbfill)。`render_geotiff_track.py`も同じ関数を共用する（`render_overlay.py`から`probe_video`をimportして動画尺を取得）
* 解像度: `video.output.resolution`が未指定の場合、通常動画は入力動画と同じ解像度を使うが、**Osmo 360(`.osv`)は魚眼ストリームが正方形で入力解像度をそのまま使うと不適切なアスペクト比になるため、既定で4K(3840x2160)にオーバライドする**（`scripts/render_overlay.py`の`RESOLUTION_360`）
* 時刻表示: `datetime`ウィジェットの画面表示・一括処理時の出力ファイル名とも**JSTに変換してから使用する**（`scripts/render_overlay.py`の`gps_datetime_to_jst`）。**既知の不具合**: DJIのGPSDateTimeは名目上UTCのはずだが、サンプル2本(Osmo Action/Osmo 360の両方)をQuickTimeの`CreateDate`(コンテナ標準でUTC)およびファイル名(DJIの慣例でローカル/JST時刻)と突き合わせたところ、実際には真のUTCから9時間遅れた値(＝正しいJSTから18時間遅れた値)になっていることを確認した(カメラ側のタイムゾーン処理の不具合とみられる)。そのため単純なUTC+9ではなく、**+18時間で補正**してからJSTの壁時計時刻として扱っている（`GPS_DATETIME_TO_JST_CORRECTION_HOURS`）
* **時刻表示は毎秒計算値で更新**（決定・実装済み）: `datetime`ウィジェットの時刻は、各フレームの実測`gps_datetime`(リサンプル時に欠測をffillした値)ではなく、動画t=0の実時刻(`video_anchor_epoch()`、`resolve_reliable_start_utc()`ベース)＋フレーム秒数から計算して振り直す(`render_overlay.py`の`assign_frame_datetimes()`、`--gpx`の有無によらず適用)。ffill値のままだと、GPSの欠測区間や記録間隔が数秒おきのGPXで時刻が数秒止まる/飛ぶ不具合があったため
* **開始時刻の妥当性チェック**（決定・実装済み）: 上記の+18h補正はサンプル2本から逆算した経験則のため、別の機種/ファームウェア/個体では成立せず開始時刻が大きくずれる可能性がある。そのため`render_overlay.py`の`check_start_time_sanity()`で、補正後のGPS時刻(動画の開始〜終了)と動画ファイル自体の生成時刻(可能なら`st_birthtime`、無ければ`st_mtime`)を突き合わせ、両者の差が既定15分(`START_TIME_SANITY_MAX_DIFF_HOURS`＝0.25h)を超える場合に標準エラー出力へ警告する(処理は止めない)。`render_overlay.py`/`generate_start_map.py`/`generate_landmark_panorama.py`/`render_geotiff_track.py`の全スクリプトで、動画ファイルを読み込む箇所(単一/一括処理いずれも)から共通で呼び出す(`render_geotiff_track.py`の`--time`+`--gpx`のみで`--video`を省略するモードは動画ファイルが無いため対象外)。
  * 閾値の根拠: `st_birthtime`(macOS)はファイル名に埋め込まれた撮影開始時刻と秒単位で一致するほど精度が高いことを実データで確認済み。一方で実際に、GPS未ロックのまま`GPSDateTime`が全フレーム同一値に固着し、補正後のGPS時刻がファイル生成時刻から約57分ずれた実クリップ(`DJI_20260612120048_0170_D.MP4`)を発見しており、この種の不具合を確実に検知できるよう閾値は緩めすぎない値(6時間ではなく15分)にしている
  * この場合の根本原因は+18h補正の誤りではなく、**GPS自体が測位できずGPSDateTimeが起動/前回ロック時の値のまま更新されなかったこと**(緯度経度も動画全体で1点に固着していることから裏付けられる)
  * `--gpx`使用時の自動フォールバック（決定・実装済み）: 上記のケースでは動画本体のGPSDateTimeが壊れているため、GPXとの実時刻突き合わせ(GPXは動画本体より信頼できる前提)がそもそも狂ってしまう。そこで`render_overlay.py`の`resolve_reliable_start_utc()`で、`check_start_time_sanity()`と同じ基準でGPSDateTimeとファイル生成時刻の乖離を検知した場合、GPSDateTimeの代わりに**ファイル名(DJI/Osmoの命名規則`<PREFIX>_YYYYMMDDHHMMSS_連番_D.拡張子`、ローカル/JST時刻、`infer_start_time_from_filename()`)**、それも解析できなければ**ファイルの生成時刻**(`st_birthtime`優先。撮影開始時刻に一致するためそのまま使う。無ければ`st_mtime`は撮影終了時刻のため動画長を差し引いて開始時刻を逆算する)から推定した時刻にフォールバックして`--gpx`との突き合わせに使う(処理は止めず標準エラー出力に警告のみ)。`render_overlay.py`の`apply_gpx_priority()`、`generate_start_map.py`/`generate_landmark_panorama.py`のGPX開始地点上書き、`render_geotiff_track.py`の`render_video()`/`render_jpeg()`の航跡カットオフ時刻(`anchor_epoch`引数)で使う。`render_geotiff_track.py`の`--video`省略(gpx_only)モードはGPXそのものがテレメトリ源のため対象外
  * テスト: `tests/test_render_overlay.py`
* サンプル動画: `output/overlay_sample.mov`（`sample_video/DJI_..._0073_D.MP4` + `config.example.yaml` から生成）
* 既知の未調整点（今後の課題）: `position`/`datetime`ウィジェットのパネル高さが2行テキストに対して小さく見切れ気味、コンパスの方位数値ラベルがやや視認しにくい → `config.example.yaml`のサイズ調整やパネルデザインの改善余地あり
* `--gpx`オプション（決定・実装済み）: `render_geotiff_track.py`と同じくGPXファイル(時刻付きtrkpt必須)を渡せるが、こちらは航跡線の描画ではなく、位置・進行方向・速度・日時のウィジェット表示そのものを**優先度1でGPX側の値に差し替える**用途(`scripts/render_overlay.py`の`apply_gpx_priority()`)。動画本体のDJIメタデータより高精度・広範囲(別デバイスでロギングした、動画の前後を含む航海記録)なGPXがある場合に使う想定
  * 突き合わせは実時刻(UTC epoch秒)で行う: 動画のt=0が指す実時刻を、間引き前のテレメトリ先頭行の`gps_datetime`(`gps_datetime_to_utc()`でUTC化)から`sample_time`を差し引いて求め、`resample_to_video_seconds()`後の各フレーム(`_sec`)に加算して`_utc_sec`とする。GPX側も同様に各点の実時刻(UTC epoch秒)をキーにする
  * GPXの記録範囲(先頭trkpt〜末尾trkptの時刻)に収まるフレームのみ「マッピングできた」とみなしGPX側の値(`lat`/`lon`/`gps_datetime`/`speed_kt_smooth`/`heading_deg_smooth`)を採用する。範囲外のフレームは従来通り動画本体のテレメトリにフォールバックする(何秒がGPX/動画どちらから来たかを標準エラー出力にログする)
  * GPX側のテレメトリは`telemetry.load_telemetry_from_gpx()`(GPXの連続点から`compute_speed_heading()`で速度/進行方向を算出)を再利用。この関数と`load_gpx_track()`は元々`render_geotiff_track.py`にあったが、`render_overlay.py`との相互import(循環import)を避けるため`scripts/telemetry.py`に移動した(両スクリプトが依存関係のないtelemetry.pyから読み込む形に統一)
  * テスト: `tests/test_render_overlay.py`(`apply_gpx_priority()`の優先/フォールバック境界を検証)
  * **動画本体にGPSが無い場合のGPXのみモード**（決定・実装済み）: GPSリモコン未接続のOsmo Action等、djmdトラックにGPS行が1つも無い動画は、従来`extract_frames()`が空のDataFrameで落ちていた。`--gpx`指定時は`render_overlay.py`の`telemetry_from_gpx_only()`で、撮影開始時刻をファイル名(無ければファイル生成時刻)から推定し、動画の各秒に対応する実時刻のGPX値を割り当てる。GPXの記録範囲と全く重ならない動画はスキップ(失敗扱い)、一部だけ重なる場合は範囲外の秒をGPXの端の値で埋める。`--gpx`無しでGPSも無い動画は明示的なエラーにする(`load_video_telemetry()`)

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
  * ディレクトリ一括処理（決定・実装済み）: `--input-dir`/`--output-dir`にも対応（`render_overlay.py`と同じ方式、対象拡張子は`render_overlay.VIDEO_EXTENSIONS`を共用）。出力ファイル名は`<元のファイル名>_start_map_<動画開始時のGPS日時、JST>.png`（`--gpx`はこの場合も動画1本ごとにその開始時刻で個別にマッチングする。1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示）
  * `--gpx`オプション（決定・実装済み）: 開始地点の緯度経度を、動画本体のGPSより高精度・広範囲なGPXの値で上書きする（`--video`と併用必須。基準となる開始時刻を動画側のGPS日時から得る必要があるため）。動画開始時刻（`render_overlay.gps_datetime_to_utc()`でUTC化）をGPXの前後2点で線形補間する`telemetry.interpolate_gpx_latlon()`を使用。動画開始時刻がGPXの記録範囲外の場合は動画側のGPSにフォールバックし警告を出力する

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
* `--gpx`オプション（決定・実装済み）: `generate_start_map.py`と同じ用途・実装（`telemetry.interpolate_gpx_latlon()`）で、ランドマーク検索の中心となる開始地点の緯度経度をGPXの値で上書きする。標高(`alt`)はGPXに含まれないため引き続き動画側の値を使う。方位推定(`estimate_front_heading`)はGPX非対応のまま（動画本体のGPS進行方向 or `--heading-deg`のみ）
* ディレクトリ一括処理（決定・実装済み）: `--input-dir`/`--output-dir`にも対応（`render_overlay.py`と同じ方式）。対象拡張子は`.osv`のみ（Osmo 360専用機能のため、`render_overlay.VIDEO_EXTENSIONS`の`.mp4`/`.mov`は対象外）。出力ファイル名は`<元のファイル名>_landmarks_panorama_<動画開始時のGPS日時、JST>.png`（+ `_photo`/`_labels`/`_map`）。1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示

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
* 矢印の見た目: `render_overlay.py`のコンパス針と同じ矢羽根型デザイン・同じ赤(`HEADING_ARROW_COLOR`)を再利用。大きさはGeoTIFFの短辺に対する%指定(`--arrow-size-pct`、デフォルト6%)
* 矢印に加え、進行方向へ伸びる赤い点線(`draw_heading_line`、矢印と同色)も描画する。長さはGeoTIFFの短辺に対する%指定(`--heading-line-length-pct`、デフォルト20%)。停止中(円マーカーの場合)は進行方向が信頼できないため点線も描画しない
* `--jpeg`オプション: 動画を出力せず、クリップ全体の平均位置(緯度経度の単純平均)・平均進行方向(循環平均、`heading_deg_smooth`の単位ベクトル平均)・平均速度でマーカーを1回だけ描いた静止画(JPEG)を1枚出力する(`render_jpeg()`)。動画の1fps化・タイムコード同期(`resample_to_video_seconds`)は複数フレームを並べるための仕組みで1枚出力には不要なため使わない。一括処理時のファイル名は動画ファイル名を含まず、開始時刻(JST)のみ(例: `20260610T130034.jpg`)
* 停止中(速度が`STOPPED_SPEED_THRESHOLD_KT`＝0.1kt以下)は、GPS進行方向がノイズで大きくぶれ矢印の向きが信頼できないため、矢印の代わりに向きを持たない小さな円(`draw_stopped_marker`)で位置のみ表示する
* 出力: 背景が不透明のため、他のダッシュボードオーバレイ(ProRes 4444)とは異なり通常のMP4(H.264/yuv420p)。描画は1秒に1枚だが、1fpsのMP4はPremiere Proで約60フレーム以降が読み込めないエラーになったため、ffmpegの`-vf fps=10`で同じ絵を複製して**10fps**で出力する(`OUTPUT_FPS`)。絵は1秒ごとにしか変わらないのでキーフレーム間隔は10秒(`-g 100`)にしてファイルサイズを抑える（GPS更新頻度に合わせる方針・元動画のタイムコードとの同期方法(`telemetry.py`の`resample_to_video_seconds()`)は`render_overlay.py`と同じ）
* GPS軌跡がGeoTIFFの範囲外に出るフレームは矢印を描画せず警告のみ（全フレーム範囲外ならエラー終了）
* ディレクトリ一括処理(`--input-dir`/`--output-dir`)にも対応（`render_overlay.py`と同じ方式）。同じGeoTIFFを背景に、ディレクトリ内の対象拡張子(`.mp4`/`.mov`/`.osv`)の動画をすべて処理する。出力ファイル名は`<元のファイル名>_geotiff_track_<動画開始時のGPS日時、JST>.mp4`（1本の処理が失敗しても残りは続行し、最後に失敗一覧を表示）
* `--gpx`オプション（決定・実装済み）: GPXファイル(時刻付きtrkpt必須)を渡すと、そのGPXの航跡のうち**各フレームの時刻まで**の区間を黄色の折れ線(`GPX_TRACK_COLOR`、`draw_track()`)で背景に重ねて描く。動画本体のGPSテレメトリ(DJIメタデータ、クリップの尺分しかない)とは別に、より長い期間の航海記録(例: 別デバイスでロギングした1日分のGPXなど)を「現在地に至るまでの軌跡」として可視化する用途
  * 時刻の突き合わせ: DJIの`GPSDateTime`生値は真のUTCより9時間遅れている(既知の不具合、上記の+18時間JST補正と同根)ため、`render_overlay.py`の`gps_datetime_to_utc()`(+9時間補正)で真のUTCに変換してからGPXの時刻(標準的にUTC)と比較する(`track_up_to()`)
  * `--jpeg`時は複数フレームがないため、クリップ末尾(=動画の終了時刻)までの航跡を1回だけ描く
  * GPXの名前空間はバージョン(1.0/1.1)により異なるためタグのローカル名のみで判定して読む(`load_gpx_track()`)。時刻なしのtrkptは対象外
* `--time`オプション（決定・実装済み）: 動画本来の尺・タイムコード(t=0起点)ではなく、指定した実時刻(JST、`HHMMSS`形式)を起点に`--duration-seconds`(デフォルト60秒)分だけを切り出す。長時間の連続録画から任意の1分間を取り出す用途を想定
  * 日付は指定できないため、その動画のテレメトリ先頭のGPS日時(JST)と同じ日付とみなす(`resolve_absolute_start_jst()`)
  * フレームの並べ方は通常モード(`resample_to_video_seconds()`、動画のt=0起点)とは別に、実時刻(GPSDateTimeから求めたUTC秒)を基準に1秒刻みでリサンプルする`resample_to_absolute_seconds()`を用意した(欠測のffill/bfillという埋め方針は共通)。指定範囲が動画のテレメトリと全く重ならない場合はエラー終了する
  * `--jpeg`と併用した場合は、クリップ全体ではなく指定した実時刻の範囲内の行だけ(`filter_by_absolute_window()`)を平均してマーカーを描く
  * 出力動画には、指定した実時刻を起点とするQuickTime/MP4タイムコードトラックをffmpegの`-timecode`オプションで埋め込む(開始は秒単位のためフレーム部分は常に`:00`)。動画編集ソフトで読み込んだ際のタイムコード表示が指定した実時刻から始まるようにするため
  * 出力ファイル名は`<動画/GPXの日付のJST日付>_<指定した--time>.mp4`(`YYMMDD_hhmmss.mp4`、例: `260610_130034.mp4`。`--jpeg`併用時は`.jpg`)。一括処理時は自動でこの名前になる。単一ファイル処理(`--output`)では、`--output`を明示指定すればそのファイル名を使うが、`--time`指定時は`--output`自体を省略でき、その場合はコマンドを実行したディレクトリにこの規則で自動生成する(`default_time_output_path()`)
    * `make install`で導入されるラッパー(`util/bin_wrapper.sh.tmpl`)は、repoのvenvを使うために実行前にリポジトリのディレクトリへ`cd`する。そのため単純に`Path.cwd()`を使うと出力先がリポジトリのディレクトリになってしまう(既知の不具合として発覚・修正済み)。ラッパー側で元のディレクトリを環境変数`DASHBOARD_INVOKED_FROM`に退避するようにし、`default_time_output_path()`はそれを優先して使う(スクリプトを直接実行した場合は未設定なので`Path.cwd()`にフォールバックする)
  * `resample_to_absolute_seconds()`は、位置(`lat`/`lon`)を実測点間で**時刻による線形補間**する(速度・進行方向はその区間の値＝次の点の値でbfill。共通関数`telemetry.fill_at_seconds()`。`render_overlay.py`の`apply_gpx_priority()`/`telemetry_from_gpx_only()`も同じ関数でGPXを各秒に割り当てている)。GPXは記録間隔が10秒程度と疎なことがあり、単純なffillだとマーカーが記録間隔の間止まって次の点で飛ぶ(フレームが抜けたように見える)不具合があったため。同じ理由で`render_video()`の黄色の航跡も、最後のGPX点で止めず現在時刻の補間位置(`interpolate_gpx_latlon()`)まで伸ばしている
  * `resample_to_absolute_seconds()`は、GPXのサンプル間隔が動画のGPS(概ね毎秒更新)より疎で、切り出しウィンドウ内に実測値が1つも無いケースにも対応している(実測値のインデックスとウィンドウのインデックスを合流させてffill/bfillしてから、最後にウィンドウ分だけ取り出す)
  * `--time`指定時は`--video`を省略できる(決定・実装済み)。その場合`--gpx`が必須になり、位置・進行方向・速度・日時のすべてを`--video`のDJIテレメトリの代わりにGPXから推定する(`load_telemetry_from_gpx()`。GPXの連続する点同士の距離・方位から`telemetry.compute_speed_heading()`を再利用して算出)。長時間の航海記録(GPX)の中から、対応するDJI動画クリップを用意していない任意の1分間だけを単体で切り出したい用途を想定
    * 日付推定: `--video`使用時はテレメトリ先頭行の日付をそのまま使えばよいが(動画は数十分程度で日付をまたぐことが実質無いため)、GPXは複数日にまたがりうるため、GPXに含まれるJST日付それぞれについて指定時刻を試し、GPXの実測範囲(先頭〜末尾の時刻)に収まる日付を採用する(`resolve_absolute_start_jst_from_gpx()`)。該当日付が0件/複数件(同じ時刻が複数日にヒットする疎なGPX)の場合はエラー終了する
    * `--video`省略時はバッチ処理(`--input-dir`/`--output-dir`)非対応(処理対象の動画ファイル群という概念自体が無いため)。単一ファイル出力(`--output`)のみ
* テスト: `tests/test_render_geotiff_track.py`（座標変換・回転角計算・GPXパース・時刻フィルタ・`--time`関連(`parse_time_arg`/`resolve_absolute_start_jst`/`resolve_absolute_start_jst_from_gpx`/`load_telemetry_from_gpx`/`resample_to_absolute_seconds`/`filter_by_absolute_window`)の純粋関数のみを対象。`earth_studio_to_geotiff.py`が書き出した回転済み変換行列を読み戻して往復整合性も確認している）。`tests/test_telemetry.py`で`resample_to_video_seconds()`の同期ロジック(先頭欠測・途中欠測のケース含む)と`interpolate_gpx_latlon()`(前後点の線形補間・範囲外でNoneを返すこと)を検証

## 未決定事項（TODO）

* ダッシュボードの見た目の微調整（ウィジェットのパネルサイズ・レイアウトの改善）
* カメラ絶対方位の手動キャリブレーション方法（上記制約の恒久対応）
* パノラマのラベル密度が高い場合の重なり回避の改善（現状は簡易な行ずらしのみ）




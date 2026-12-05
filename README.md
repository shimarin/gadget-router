# gadget-router

OBSブラウザソース用ガジェットのHTTP・WebSocketアクセスを、単一ポート（既定はloopback）からUnixドメインソケット（UDS）へ中継するPythonサービスです。

```text
http://127.0.0.1:18765/clock-a1b2c3d4/path?key=value
                       ↓
$XDG_RUNTIME_DIR/gadget-router/clock-a1b2c3d4.sock
                       ↓
                    /path?key=value
```

## 導入

Python 3.11以上とaiohttp 3.10以上が必要です。Gentooでは `dev-python/aiohttp` が依存パッケージです。

プロジェクトのディレクトリで、一般ユーザーとしてインストールします。

```sh
make install
```

Python・aiohttpのバージョンを確認して、実行ファイルを `~/.local/bin/gadget-router`、systemdユーザーユニットを `~/.config/systemd/user/gadget-router.service` に配置します。依存パッケージのインストールは行いません。`make install` の再実行で更新できます。

手動起動は `~/.local/bin/gadget-router`、インストール前の試用は `python3 gadget_router.py` です。インストール済みコマンドはPATH上の `python3` を使用します。配置だけを試す場合は `make install DESTDIR=/path/to/staging` でインストール先にステージング用prefixを付けられます。

### systemdユーザーサービス

```sh
systemctl --user daemon-reload
systemctl --user enable --now gadget-router.service
journalctl --user -u gadget-router.service -f
```

ログイン時に起動し、異常終了時には1秒後に再起動します。OBSの起動前にrouterを起動してください。

設定を変える場合は `systemctl --user edit gadget-router.service` で、例えば次のoverrideを追加します。

```ini
[Service]
ExecStart=
ExecStart=%h/.local/bin/gadget-router --port 18766
```

その後 `systemctl --user restart gadget-router.service` を実行します。更新時も `make install` の後に `systemctl --user daemon-reload` と `systemctl --user restart gadget-router.service` を実行してください。

## オプション

| オプション | 既定値 | 説明 |
|---|---|---|
| `--host` | `127.0.0.1` | listen IPアドレス。`::` はデュアルスタック（IPv4+IPv6）でリッスンします。非loopbackも指定可能ですが、起動時に警告を出力します |
| `--port` | `18765` | listenポート |
| `--socket-dir` | `$XDG_RUNTIME_DIR/gadget-router` | ガジェットsocketのディレクトリ |
| `--connect-timeout` | `3` | UDS接続のタイムアウト秒数 |
| `--debug-cors` | 無効 | `Access-Control-Allow-Origin: *`を付与しOPTIONSに204を返す |

`XDG_RUNTIME_DIR`がない環境では `--socket-dir` が必要です。デバッグCORSはcredentials付きリクエストには対応しません。

## ガジェット側の契約

デバッグ時には `http://127.0.0.1:18765/` を開くと、socketディレクトリに存在するサービスへのリンクを名前順に表示します。有効なサービス名を持つ `.sock` のUnixソケットのみが対象です。接続確認は行わないためstale socketも表示されます。一覧はアクセスごとに取得し、キャッシュしません。

- `<NAME>.sock`でHTTPを待ち受けます。ガジェット側にTCPポートは不要です。
- NAMEはASCII英数字で始まり、以降は英数字・`.`・`_`・`-`のみです。`..`は使用できません。UUID等を含む名前で複数インスタンスを区別できます。
- LinuxのUDSパスは終端を除き107バイト以内です。routerは長すぎるパスを400で拒否します。
- `/NAME/`を剥がして転送します。`/NAME`はクエリを保持して`/NAME/`へ308リダイレクトします。
- HTML・JS内では相対URLを使用してください。例えば `fetch('./data')`、`new WebSocket(new URL('./ws', location.href).href.replace(/^http/, 'ws'))`。`/data`のようなルート絶対URLは別サービス名として解釈されます。
- upstreamのルート相対`Location: /path`は`/NAME/path`に書き換えます。HTML・JS・絶対URL・cookieのPathは書き換えません。
- `Host`は元の値を保持し、`X-Forwarded-For/Host/Proto/Prefix`をrouterが設定します。
- socket不在・接続拒否・接続タイムアウト等は503になります。upstream自身の404や500等はそのまま中継します。
- stale socketを削除する責任はガジェットにあります。routerはsocketを削除しません。ガジェットの起動時に自身のstale socketをunlinkしてからbindしてください。
- HTTPのボディは双方向ともストリーミングで中継します。SSE・長時間接続を許容するため、応答全体・読み取り時間のタイムアウトは設けていません。
- WebSocketはテキスト・バイナリ・サブプロトコルに対応します。ping/pongは各接続で処理し、圧縮はupstream側では無効です。
- 正常ページ表示後のガジェット停止に伴う再接続・表示維持はガジェット側で実装してください。routerの再試行ページは接続失敗時のみに表示されます。

### 自動復帰とキャッシュ

503ページは透明背景の中央に、表示領域に合わせたスピナー（最大48px）を表示します。120×96px以上の領域では短い「待機中」ラベルを添え、それより小さい領域ではスピナーのみになります。サービス名はツールチップとアクセシビリティ用ラベルに含めます。

503ページは`meta name="gadget-router-error"`で識別できます。同じURLを1・2・4・8・16・30秒の指数バックオフでリロードし、その後は30秒間隔で繰り返します。試行回数はURLごとのsessionStorageに保存し、2分以上間が空くとリセットします。sessionStorageが利用できない場合は1秒間隔になります。

すべての応答（エラーを含む）に`Cache-Control: no-store, no-cache, must-revalidate, max-age=0`、`Pragma: no-cache`、`Expires: 0`を付けます。ETag・Last-Modifiedを除去し、upstreamへのIf-None-Match・If-Modified-Sinceも除去します。

router自体が停止している間のCEFネットワークエラーページは自動復帰の対象外です。systemdの再起動でrouterの停止時間を短くします。

## 検証

```sh
make test
```

テストは一時ディレクトリのUDSとランダムなloopbackポートを使用します。

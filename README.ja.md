# aisesh

English: [README.md](README.md)

Claude Code と Codex CLI のローカルセッションログを横断して全文検索するツールです。「先週どのセッションであのバグを直したんだっけ」を、grep より速く、両CLIまとめて探せます。

![screenshot](docs/screenshot.png)

## 特徴

- Claude Code と Codex CLI の両方のセッションログを1つの索引で横断検索します
- 単一ファイル `aisesh.py` で動き、依存は Python 3.9+ の標準ライブラリだけです(SQLite 3.34+ が必要)
- SQLite FTS5 の trigram tokenizer を使っているため、日本語を含むCJKテキストの部分一致検索が効きます
- データはすべてローカルに留まります。外部への送信は一切なく、ダッシュボードのサーバも 127.0.0.1 にのみバインドします
- CLI とブラウザのGUIダッシュボードの両方から使えます

## 必要環境

- Python 3.9 以上
- SQLite 3.34 以上(trigram tokenizer に必要)

## インストール

git clone して `aisesh.py` を PATH の通った場所に symlink するだけです。依存パッケージのインストールはありません。

```sh
git clone https://github.com/tatsuhitofuruta/aisesh.git
ln -s "$PWD/aisesh/aisesh.py" /usr/local/bin/aisesh
```

## 使い方

### ダッシュボード

```sh
aisesh serve
```

ブラウザでGUIダッシュボードが開きます(既定ポート 8378)。検索、セッション一覧、ソース・プロジェクト等でのフィルタ、resume コマンドのコピーができます。

### CLI

```sh
# 横断全文検索
aisesh search "timezone bug"

# ソース・プロジェクト・発言者・期間で絞り込み
aisesh search "auth refactor" --source codex --project myapp --role user --days 30

# 最近のセッション一覧
aisesh recent

# 索引の統計
aisesh stats

# 索引の差分更新(検索時にも自動で走ります)
aisesh index

# 索引をゼロから作り直す
aisesh index --rebuild
```

`search` の主なオプション: `--source claude|codex` / `--project <部分一致>` / `--role user|assistant` / `--days N` / `-n N`(表示セッション数)。

## 仕組み

次の場所からセッションログを読み取り、索引を作ります。

| ソース | パス |
|---|---|
| Claude Code | `~/.claude/projects/<slug>/*.jsonl`(トップレベルのみ) |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` |
| Codex(アーカイブ) | `~/.codex/archived_sessions/`、`~/.codex/sessions-archive/` |
| Codex セッションタイトル | `~/.codex/session_index.jsonl` |

索引は `$XDG_CACHE_HOME/aisesh/index.db`(既定 `~/.cache/aisesh/index.db`)に置かれます。

索引するのはユーザーの発言とアシスタントの地の文だけです。tool_result、system-reminder、ハーネスが注入するテキストは除外します。サブエージェントへの委譲本文は検索対象に含めます。

そのほかの動作:

- 3文字未満のクエリは trigram の対象外のため、LIKE 検索に自動でフォールバックします(エスケープ済み)
- Codex は resume するたびに rollout ファイルが分かれますが、スレッドID単位に集約して1セッションとして表示します

## 環境変数

| 変数 | 意味 |
|---|---|
| `AISESH_DB` | 索引DBのパス |
| `AISESH_PORT` | `serve` のポート |

## パフォーマンス

作者環境での実測です(2026-07)。約2,400セッションファイル・約16.5万メッセージに対して、初回索引が約60秒、差分更新は1秒未満でした。DBサイズは約670MB(元ログ約5GB)です。

## SeshBar (おまけ、macOSのみ)

メニューバーに常駐する小さなランチャーです。Open Dashboard / Reindex / Restart Server / Quit (server keeps running) のメニューを持ち、起動時にサーバが立っていなければ自動で起動します。Quit してもサーバは動き続けます。

```sh
cd SeshBar && ./build.sh   # ビルドして ~/Applications へ配置
```

ログイン時に常駐させる LaunchAgent の例は [README.md](README.md) を参照してください。

## 注意点

Claude Code / Codex のログ形式は公開仕様ではないため、将来のバージョンで動かなくなる可能性があります。パーサは防御的に書いてあり、解釈できない行は黙って読み飛ばします。動作確認は 2026-07 時点の Claude Code / Codex(Desktop・CLI)で行っています。

## ライセンス

MIT

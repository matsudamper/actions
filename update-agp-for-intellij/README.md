# Update AGP for IntelliJ IDEA Action

IntelliJ IDEA の安定版で使用できる Android Gradle Plugin (AGP) の最新安定版を検出し、Gradle のバージョンカタログに対する Draft PR を作成する。

## 使い方

利用するリポジトリの Workflow から呼び出す。デフォルトブランチに対して AGP のバージョンキーだけを更新するため、checkout は不要。

```yaml
name: Update AGP
on:
  schedule:
    - cron: '0 2 * * *'
  workflow_dispatch:

permissions:
  contents: write
  pull-requests: write

concurrency:
  group: intellij-agp-update
  cancel-in-progress: false

jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - uses: matsudamper/actions/update-agp-for-intellij@<commit-sha>
```

リポジトリの Actions 設定で、GitHub Actions に PR を作成できる権限が必要。Renovate でも AGP を更新している場合は、利用側の設定で AGP 関連の更新を除外する。

## 更新判定

JetBrains の[製品リリースAPI](https://data.services.jetbrains.com/products/releases?code=IIU&latest=true&type=release)から最新安定版の build を取得し、その build に対応する Android プラグインを[公式ダウンロードAPI](https://plugins.jetbrains.com/docs/marketplace/plugin-update-download.html)で解決する。特定のIDE版を使用している場合は `intellij_build` で指定できる。

プラグインZIP内の `android/lib/studio-platform.jar` に含まれる `com/android/version.properties` を読み、安定版IDEの [AgpReleaseBranchProvider](https://github.com/JetBrains/android/blob/idea/263.9005.84/android-common/src/com/android/tools/idea/flags/overrides/AgpReleaseBranchProvider.kt) の判定に従う。 `isAgpReleaseBranch=true` なら `buildVersion`、そうでなければ `lastStableBuildVersion` を使用する。[同じ major/minor の安定版パッチにも対応する判定](https://github.com/JetBrains/android/blob/idea/263.9005.84/project-system-gradle/src/com/android/tools/idea/gradle/plugin/AgpVersions.kt)に従い、上限の系列までを対象に、[Google Maven の AGP 一覧](https://dl.google.com/dl/android/maven2/com/android/tools/build/gradle/maven-metadata.xml)から最も新しいものを選ぶ。

Androidプラグインの更新IDを含むキーで小さな互換性メタデータだけをキャッシュする。取得・解析に失敗した場合や上限の形式が変わった場合は、PRを作成・変更せず失敗する。IDEの互換性上限を検出するものであり、個別プロジェクトでのGradle/Kotlinとの互換性やビルド成功は保証しない。

## PRの扱い

- 適用済みのバージョンより新しい候補がある場合だけ Draft PR を作成する。
- 同じ候補の未完了PRは再利用する。新しい候補に変わった場合は新しい Draft PR を作成してから古い自動生成PRを閉じる。同じ候補を維持する限り、毎回作り直さない。
- 更新不要になった場合はこの Action が生成した古い PR を閉じる。手動PRやRenovateが作成したPRは閉じない。
- PR は自動マージしない。デフォルトの `GITHUB_TOKEN` で作成した PR の CI は GitHub の[承認待ちルール](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)に従う。
- CI を実行するときは Draft PR を Ready for review に変更し、必要なら GitHub の Approve workflows to run を選択する。Ready for review に変更した際に CI を自動起動したい場合は、利用側CIの `pull_request.types` に `ready_for_review` を追加する（既存の `opened`、`synchronize`、`reopened` も維持する）。別のカスタムトークンを使う場合は作成時からCIが実行される可能性がある。

## 入力引数 (Inputs)

| 名前 | 説明 | 必須 | デフォルト値 |
| :--- | :--- | :--- | :--- |
| `version_catalog` | リポジトリルートからのバージョンカタログの相対パス | No | `gradle/libs.versions.toml` |
| `version_key` | `[versions]` 内のAGPのキー。単純な文字列バージョンが対象 | No | `agp` |
| `intellij_build` | IntelliJ IDEAのbuild番号（例：`263.9005.84`）。空なら最新安定版 | No | 空 |
| `token` | contents/write・pull-requests/write 権限を持つ GitHub token | No | `github.token` |
| `dry_run` | 対応AGPの検出のみ行い、PR・ブランチを変更しない | No | `false` |

## 出力引数 (Outputs)

| 名前 | 説明 |
| :--- | :--- |
| `intellij_build` | 検出したIntelliJ IDEAのbuild番号 |
| `agp_version` | 対応する最新安定版AGP |
| `pull_request_url` | 作成または再利用されたPRのURL。更新がない場合やdry runの場合は空 |

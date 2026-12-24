# Homebrew Formula：命令行版 Workbench
#
# 1) 用 packaging/make-homebrew-tarball.sh 生成 tarball；
# 2) 发布到 GitHub Release，把 url 换成真实地址（sha256 由打包脚本自动填入）；
# 3) brew install ./workbench.rb 或放进 tap 后 brew install <tap>/workbench；
# 4) wb doctor 自检，wb serve 启动工作台（默认 http://127.0.0.1:8787）。
class Workbench < Formula
  desc "Local task workbench with code/document spaces and agent execution"
  homepage "https://github.com/your-org/py-agent-shell"
  version "0.1.0"
  url "https://github.com/your-org/py-agent-shell/releases/download/v0.1.0/workbench-homebrew-0.1.0.tar.gz"
  sha256 "REPLACE_WITH_SHA256"

  depends_on "python@3.12"

  def install
    target = share/"workbench"
    target.mkpath
    (target/"lib").mkpath
    cp_r "workbench/.", target/"lib"
    cp "requirements-cli.txt", target
    bin.install "wb"
  end

  def caveats
    <<~EOS
      首次运行 wb 会在 ~/.workbench 创建独立 venv 并安装最小依赖。
      数据、备份、导出、代码空间默认都在 ~/.workbench 下，不写入 Homebrew prefix。
      用 WORKBENCH_DATA_HOME 可改数据目录；WORKBENCH_DB_URL 可切到远程 MySQL。
    EOS
  end

  test do
    assert_predicate bin/"wb", :executable?
  end
end

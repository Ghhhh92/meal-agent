#!/bin/sh
# ============================================================================
# pre-push 钩子：禁止直接 push 到 main（必须走分支 + PR）
# ----------------------------------------------------------------------------
# 为什么需要它：
#   本仓库是 GitHub Free + 私有仓库，**开不了分支保护**（官方明文：私有仓库需 Pro）。
#   所以在拿到学生包 Pro 之前，这条纪律只能靠本机钩子 + 站会抽查来兜。
#
# 安装方式（每人在自己的仓库根目录各跑一次；.git/hooks/ 不进版本控制，不会自动同步）：
#   cp scripts/pre-push.sh .git/hooks/pre-push
#   chmod +x .git/hooks/pre-push
#
# 验证是否装好（应该被拒绝并打印 ❌，返回非 0）：
#   git checkout main && git commit --allow-empty -m "test" && git push
#
# 卸载：rm .git/hooks/pre-push
# ============================================================================

# git 通过 stdin 传入待推送的 ref，每行格式：
#   <local_ref> <local_sha> <remote_ref> <remote_sha>
while read -r local_ref local_sha remote_ref remote_sha; do
    # 删除分支的推送（local_ref 为 "(delete)"）不拦，那是另一回事
    if [ "$local_ref" = "(delete)" ]; then
        continue
    fi

    if [ "$remote_ref" = "refs/heads/main" ]; then
        echo ""
        echo "❌ 禁止直接 push 到 main。"
        echo ""
        echo "   本项目的规矩：所有改动走「分支 + PR」，main 必须始终能跑。"
        echo ""
        echo "   这样做："
        echo "     git checkout -b feat/你的角色-做的事    # 1. 建分支"
        echo "     git add . && git commit -m \"[角色] 说明\"  # 2. 提交"
        echo "     git push -u origin feat/你的角色-做的事   # 3. 推分支"
        echo "     # 4. 打开 GitHub，点 Compare & pull request"
        echo ""
        echo "   如果这次是紧急修复且已和 A 说好，可以临时绕过："
        echo "     git push --no-verify"
        echo "   —— 但绕过之后必须在群里说明原因。"
        echo ""
        exit 1
    fi
done

exit 0

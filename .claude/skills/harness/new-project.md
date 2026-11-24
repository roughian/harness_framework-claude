`/harness`의 H 절이다. 전체 지도와 오케스트레이터 원칙은 같은 폴더의 `SKILL.md`에 있다.

# H. 새 프로젝트로 시작하기

이 저장소를 그대로 clone하면 원격(origin)이 프레임워크 저장소를 가리킨다. 새 프로젝트는 원격을 바꿔 자기 저장소에 올린다.

```bash
git clone https://github.com/roughian/harness_framework-claude.git my-app
cd my-app
git remote rename origin framework        # 프레임워크 원본. 업데이트를 받을 때만 쓴다(필요 없으면 git remote remove origin)
# GitHub에서 빈 저장소 my-app을 만든 뒤
git remote add origin https://github.com/<아이디>/my-app.git
git push -u origin main
gh repo set-default <아이디>/my-app        # pr_review.py가 이 저장소를 쓰게 한다
scripts/install_git_hooks.sh               # pre-push 리뷰 훅
```

- 그다음 CLAUDE.md·`docs/`를 채우고 `/harness`로 진행한다. `phases/`, `docs/PROGRESS.md`, `docs/LESSONS.md`의 프레임워크 기록은 새 프로젝트에 맞게 비운다.
- 프레임워크 업데이트를 받으려면 `git fetch framework && git merge framework/main`(충돌은 프로젝트 쪽 문서에서 주로 난다).

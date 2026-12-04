## Summary
- What changed and why (link the live incident / operator ask it fixes)

## Merge-timing rule (learned the hard way: #187, #188, #190, #195, #196 all merged mid-branch and stranded later commits)
- [ ] **All commits are pushed BEFORE this PR is mergeable / gets merged.** Never push to a branch after its PR has been merged or marked ready - GitHub merges whatever the tip is at click time, and later commits land on a closed PR and never reach `main`.
- [ ] Before merging, confirm: `git log origin/main..<branch>` is exactly the intended commit set, and after merging, `git fetch && git log origin/main -1` shows the branch tip (not an earlier commit).
- [ ] If a PR was merged mid-branch: package the stranded commits (`git log origin/main..<branch>`) into a follow-up PR immediately.

## Verification
- Harnesses run bare (no outer timeout wrappers), one suite per command - each prints its own duration:
  - `python3 services/web-gui/proof.py` (~4 min)
  - `python3 services/chat-tunnel/proof.py`
  - `python3 tests/test_services_wiring.py`
  - `python3 tests/test_presence.py`, `bash tests/test_shell24.sh`, `python3 services/db-search/harness.py`, `python3 tests/test_leveling_guide.py`
- Paste the pass/fail lines.

# Refuter r1 dispatch attempt

- The requested `opencode-go-6/deepseek-v4.1-flash` route returned `Go usage limit exceeded` before a worker started.
- The fallback `opencode-go-3/deepseek-v4.1-flash` started, read the lane preflight artifacts, detected that immutable `todo.r0.md` still declared Go6, and exited before reading VOD source or the first-pass receipt. The route mismatch is not treated as a review result.
- No target file changed; the content manifest is reused unchanged for r2.
- The r2 lane declares Go3 in both its immutable TODO and dispatch snapshot.

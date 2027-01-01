# 如何試作由 GitHub Actions 經 Tailscale SSH 讀取主機的 commit

> - Created: 2027-01-01
> - Last Updated: 2027-01-01
> - Related: [GitHub #660](https://github.com/shiroki9979/shiro-mlops/issues/660)、[ADR-0016](../adr/0016-make-repository-public.md)、[GitHub 儲存庫設定](../reference/github-repository-settings.md)

平台維護者可依本指南設定 tailnet、主機與 GitHub environment，手動觸發 [`host-ssh-trial.yml`](../../.github/workflows/host-ssh-trial.yml)，確認 GitHub 代管的 runner 能連進地端主機，而且只能讀到主要 checkout 目前的 commit。試作不更新主機上的部署；更新仍依[如何更新地端主機的部署](update-host-deployment.md)手動執行。

---

## 1. 前置需求

- 主機已有 OpenSSH server，維護者能以 `sudo` 修改它的設定。
- 有 Tailscale 帳號，能修改 tailnet 的 policy file 與 Trust credentials。
- 另一台裝置能加入同一個 tailnet，用來確認規則沒有擋掉其他裝置。
- 本機的 `gh` 已登入，對儲存庫有管理權限。

repo 與 Actions log 都是公開的。主機的 tailnet 位址、名稱、使用者名稱與開放的埠只放進 environment secret，不寫進 commit、PR、issue 或 workflow。以下的 `<...>` 都要換成實際的值。

---

## 2. 把主機加入 tailnet

1. 依 [Tailscale 的安裝說明](https://tailscale.com/download/linux)安裝，再加入 tailnet：

   ```bash
   sudo tailscale up --accept-dns=false
   tailscale ip -4
   ```

   - `--accept-dns=false` 讓主機沿用原本的 DNS 設定。
   - 不加 `--ssh`：Tailscale SSH 會接手 tailnet 位址的 22 埠，`authorized_keys` 的限制就不會生效。

2. 列出 tailnet 現有的裝置與它們之間需要的連線。新 tailnet 的預設規則允許所有連線，下一步會取代它。

3. 在 policy file 加入試作的 tag 與規則。下例讓使用者自己的裝置維持原本的連線，CI 節點只能連主機的 TCP 22；帶 tag 的其他裝置不算 `autogroup:member`，要另外加規則：

   ```json
   {
     "tagOwners": { "tag:ci-host-ssh-trial": ["autogroup:admin"] },
     "hosts": { "deploy-host": "<主機的 tailnet IPv4 位址>" },
     "grants": [
       { "src": ["autogroup:member"], "dst": ["*"], "ip": ["*"] },
       { "src": ["tag:ci-host-ssh-trial"], "dst": ["deploy-host"], "ip": ["tcp:22"] }
     ],
     "tests": [
       {
         "src": "tag:ci-host-ssh-trial",
         "accept": ["deploy-host:22"],
         "deny": ["deploy-host:<探測用的埠>"]
       }
     ]
   }
   ```

   預設的 `"src": ["*"]` 規則必須移除，否則 CI 節點仍能連到所有裝置。`tests` 不成立時，Tailscale 會拒絕儲存。

4. 選出探測用的埠：主機上監聽在非 loopback 位址的任何一個埠，22 除外。

   ```bash
   ss -tln
   ```

   只綁 `127.0.0.1` 的埠（例如 Compose 發布的 3000 與 5432）沒有規則也連不到，不能證明規則有效。從另一台 tailnet 裝置確認選出的埠連得到：

   ```bash
   nc -vz <主機的 tailnet IPv4 位址> <探測用的埠>
   ```

---

## 3. 限制主機上的金鑰

1. 把唯讀腳本安裝到 checkout 以外、只有 root 能改的位置。之後 checkout 的更新不會改變這把金鑰能執行的內容：

   ```bash
   sudo install -o root -g root -m 0755 scripts/print_deployed_commit.sh /usr/local/bin/print-deployed-commit
   ```

   在 `dev` 的連結工作樹執行；主要 checkout 停在 `main`，發布前還沒有這支腳本。

2. 產生試作專用的金鑰，不設密碼：

   ```bash
   ssh-keygen -t ed25519 -N '' -C host-ssh-trial -f ~/.ssh/host-ssh-trial
   ```

3. 在擁有主要 checkout 的使用者的 `~/.ssh/authorized_keys` 加入一行（git 拒絕讀取其他使用者擁有的 repo）：

   ```text
   restrict,from="100.64.0.0/10,fd7a:115c:a1e0::/48",command="/usr/local/bin/print-deployed-commit <主要 checkout 的絕對路徑>" ssh-ed25519 <公鑰>
   ```

   `from=` 是 Tailscale 分配給裝置的位址範圍；CI 節點每次加入都會拿到不同的位址，無法只列一個。

4. `restrict`、`from=` 與 `command=` 只約束這把金鑰，所以另外要讓來自 tailnet 的連線只接受金鑰。建立 `/etc/ssh/sshd_config.d/10-tailnet.conf`：

   ```text
   Match Address 100.64.0.0/10,fd7a:115c:a1e0::/48
       PasswordAuthentication no
       KbdInteractiveAuthentication no
   ```

   檢查語法與實際生效的值，再重新載入。保留目前的 SSH 連線，直到確認新連線可用：

   ```bash
   sudo sshd -t
   sudo sshd -T -C user=<使用者>,host=ci,addr=100.64.0.1 | grep -E '^(password|kbdinteractive)authentication'
   sudo systemctl reload ssh
   ```

   兩項都應為 `no`。

---

## 4. 建立 federated identity

在 Tailscale 管理主控台的 **Trust credentials** 選 **Credential → OpenID Connect**：

| 欄位 | 值 |
| :--- | :--- |
| Issuer | GitHub Actions（`https://token.actions.githubusercontent.com`） |
| Subject | `repo:shiroki9979@92085403/shiro-mlops@1343924879:environment:host-ssh-trial`，不使用 `*` |
| Scopes | 只勾 **Auth Keys** 的寫入 |
| Tags | `tag:ci-host-ssh-trial` |

記下產生的 Client ID 與 Audience。Subject 的前綴可以用下列指令核對：

```bash
gh api repos/shiroki9979/shiro-mlops/actions/oidc/customization/sub --jq .sub_claim_prefix
```

---

## 5. 建立 GitHub environment

1. 在 **Settings → Environments** 建立 `host-ssh-trial`，依 [GitHub 儲存庫設定 §2](../reference/github-repository-settings.md#environment) 的表格設定保護規則。先完成這一步再觸發 workflow：environment 不存在時，GitHub 會自動建立一個沒有保護規則的。

2. 寫入 secret。沒有 `--body` 的指令會提示輸入，值不會留在 shell 歷史：

   ```bash
   gh secret set TAILSCALE_CLIENT_ID --env host-ssh-trial
   gh secret set TAILSCALE_AUDIENCE --env host-ssh-trial
   gh secret set HOST_LOGIN --env host-ssh-trial
   gh secret set CLOSED_PORT --env host-ssh-trial
   cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub | gh secret set HOST_PUBLIC_KEY --env host-ssh-trial
   gh secret set SSH_PRIVATE_KEY --env host-ssh-trial < ~/.ssh/host-ssh-trial
   ```

   `HOST_LOGIN` 的格式是 `<使用者>@<主機的 tailnet IPv4 位址>`，`CLOSED_PORT` 是第 2 節選出的埠。host key 在主機上直接讀取，不用 `ssh-keyscan` 從網路取得。

---

## 6. 執行與驗收

1. 觸發，確認 job 停在等待核准，再到執行頁面核准：

   ```bash
   gh workflow run host-ssh-trial.yml --ref dev
   ```

2. 預期最後一個 step 的輸出如下，commit 與在主機主要 checkout 執行 `git rev-parse HEAD` 的結果相同：

   ```text
   The host is on commit <sha>
   Asked for another command, the host still ran only the fixed one
   The port in CLOSED_PORT is not reachable from CI
   ```

3. 逐項確認 workflow 測不到的限制：

   | 確認 | 做法 | 預期 |
   | :--- | :--- | :--- |
   | tailnet 只接受金鑰 | 從另一台 tailnet 裝置執行 `ssh -o PreferredAuthentications=none <使用者>@<tailnet 位址>` | `Permission denied (publickey)`，括號內沒有 `password` |
   | 私鑰不能從 tailnet 以外使用 | 從區域網路執行 `ssh -i ~/.ssh/host-ssh-trial -o IdentitiesOnly=yes -o PreferredAuthentications=publickey <使用者>@<區域網路位址>` | `Permission denied` |
   | 其他分支不能使用 environment | 從 `dev` 開一個測試分支並推送，以 `--ref <分支>` 觸發 | job 因分支不允許而失敗，沒有執行任何 step |
   | 節點不留在 tailnet | job 結束後查看 **Machines** | 節點消失；記下大約多久 |
   | 主機離線 | 在主機執行 `sudo tailscale down` 後觸發一次，再以 `sudo tailscale up --accept-dns=false` 恢復 | 最後一個 step 失敗，訊息為 `it did not answer` |

4. 檢查成功與失敗兩次執行的公開 log，確認沒有主機的位址、名稱、使用者名稱或埠。

5. 刪除本機的私鑰副本：`rm ~/.ssh/host-ssh-trial`。

6. 把結果、一次執行的耗時與結論寫進 [#660](https://github.com/shiroki9979/shiro-mlops/issues/660)。

---

## 7. 不採用時移除

1. 刪除 environment 與其中的 secret：**Settings → Environments → host-ssh-trial → Delete**。
2. 在 Tailscale 撤銷 federated identity，並移除 policy file 中的 `tag:ci-host-ssh-trial` 規則。不要恢復允許所有連線的預設規則。
3. 在主機刪除 `authorized_keys` 中 `host-ssh-trial` 那一行，以及 `/usr/local/bin/print-deployed-commit`。主機不再需要 tailnet 時，執行 `sudo tailscale logout` 並解除安裝。
4. 開 PR 移除 `host-ssh-trial.yml`、`scripts/trial_host_ssh.sh`、`scripts/print_deployed_commit.sh`、它們的測試、`tests/unit/test_workflow_permissions.py` 的對應項目、GitHub 儲存庫設定的 Environment 一節與本指南。

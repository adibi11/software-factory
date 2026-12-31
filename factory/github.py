import json


class GitHub:
    def __init__(self, run):
        self.run = run

    def api(self, path, body=None):
        args = ["gh", "api", "--hostname", "github.com", path]
        if body is not None:
            args += ["--method", "POST", "--input", "-"]
        return json.loads(self.run(args, data=json.dumps(body) if body is not None else None))

    def issues(self, name):
        page = 1
        while True:
            batch = self.api(f"repos/{name}/issues?state=open&labels=agent-ready&per_page=100&page={page}")
            yield from (i for i in batch if self.approved(i))
            if len(batch) < 100:
                return
            page += 1

    @staticmethod
    def approved(issue):
        return ("pull_request" not in issue and issue["state"] == "open" and
                any(label["name"] == "agent-ready" for label in issue["labels"]))

    def issue(self, name, number):
        item = self.api(f"repos/{name}/issues/{number}")
        if not self.approved(item):
            raise ValueError("issue approval withdrawn")
        return item

    def default(self, name):
        return self.api(f"repos/{name}")["default_branch"]

    def draft(self, name, branch, base, number, title, files, checks, attempts, summary):
        payload = dict(head=branch, base=base, draft=True, title=f"#{number} {title}"[:240],
                       body=f"Closes #{number}\n\nImplementation report\n\n" +
                       "\n".join("    " + line for line in summary.splitlines()) +
                       "\n\nChanged files\n\n" + files +
                       "\n\nPassed validation\n\n" + "\n".join("- " + check for check in checks) +
                       f"\n\nCorrection attempts: {attempts}. Only configured checks were run. "
                       "Full diagnostics are retained locally. Human review pending.")
        return self.api(f"repos/{name}/pulls", payload)["html_url"]

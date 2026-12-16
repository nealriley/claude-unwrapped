// The sign-in page. Pure, so it can be tested without AWS.
export function loginPage({password=false,expired=false,wrong=false}={}) {
  const form = password ? `<details${wrong?' open':''}><summary>Sign in with the stack password instead</summary>
<form method="post" action="/login"><label for="key">Password</label><input id="key" name="key" type="password" autocomplete="current-password" required>
${wrong?'<p class="error">That password is not right.</p>':''}<button type="submit">Open</button></form></details>` : ''
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Context</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;font:16px/1.5 system-ui,sans-serif;background:#16131a;color:#f3eee6}
main{width:min(26rem,90vw);display:grid;gap:.9rem}h1{font-size:1.4rem;margin:0}form{display:grid;gap:.75rem;margin-top:.75rem}
input,button{font:inherit;padding:.65rem .8rem;border-radius:.5rem;border:1px solid #4a4250;background:#221d28;color:inherit}
button{background:#eeb85d;color:#16131a;border:0;font-weight:600;cursor:pointer}.error{margin:0;color:#ff9a8a}
small,details{color:#a59cae}summary{cursor:pointer}pre{margin:0;padding:.7rem .8rem;border-radius:.5rem;background:#221d28;color:#eeb85d;white-space:pre-wrap}
</style></head><body><main><h1>Claude Context</h1>
${expired?'<p class="error">That sign-in link has expired or was already used. Links work once, for 60 seconds.</p>':''}
<p>This gallery signs you in with your AWS credentials. On a computer where your AWS CLI profile works, run:</p>
<pre>context.py aws open</pre>
<small>Add <code>--qr</code> to open it on your phone. If your profile uses IAM Identity Center, run <code>aws sso login</code> first.</small>
${form}<small>Hosted in your own AWS account.</small></main></body></html>`
}

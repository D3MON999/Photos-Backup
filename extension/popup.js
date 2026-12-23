// Runs only when you open this popup. The value goes to the app on this PC and nowhere else.
const say = text => { document.getElementById('text').textContent = text }
async function send() {
  const [cookie] = await chrome.cookies.getAll({ domain: 'accounts.google.com', name: 'oauth_token' })
  if (!cookie) return say('No sign-in found. In Photos Backup, click Open Google page, sign in and click I agree. Then open this again.')
  let reply
  try {
    reply = await (await fetch('http://127.0.0.1:47831/signin', { method: 'POST', body: cookie.value })).json()
  } catch { return say("Couldn't reach the app. Open Photos Backup, then try again.") }
  say(reply.error || 'Done. Go back to Photos Backup.')
}
send()

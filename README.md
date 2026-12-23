<p align="center">
  <img src="assets/readme/banner.png" alt="Photos Backup: download your Google Photos library to your own drive and check every file" width="100%">
</p>

<p align="center">
  <a href="https://github.com/D3MON999/Photos-Backup/releases/latest"><img src="https://img.shields.io/github/v/release/D3MON999/Photos-Backup?style=for-the-badge&color=ffffff&labelColor=111111&label=Latest" alt="Latest version"></a>
  <a href="https://github.com/D3MON999/Photos-Backup/releases"><img src="https://img.shields.io/github/downloads/D3MON999/Photos-Backup/total?style=for-the-badge&color=ffffff&labelColor=111111&label=Downloads" alt="Downloads"></a>
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011-ffffff?style=for-the-badge&labelColor=111111" alt="Windows 10 and 11">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-ffffff?style=for-the-badge&labelColor=111111" alt="GPL-3.0 license"></a>
</p>

<h3 align="center">
  <a href="https://github.com/D3MON999/Photos-Backup/releases/latest">Download Photos Backup</a>
</h3>

<p align="center">
  Google storage full and Gmail stopped working? Save your photos to your own drive, check every file, then clear them from Google to get your space back.
</p>

<br>

<p align="center">
  <img src="assets/readme/overview.png" alt="Photos Backup saving a library, showing progress, what uses storage and each year" width="100%">
</p>

## Why I made this

Google Photos, Gmail and Drive all share the same storage. Once it's full, Gmail stops sending and receiving mail.

That happens when the free 15 GB runs out. It also happens when a free or trial Google One plan ends: you may have saved terabytes on a 5 TB plan, and suddenly you're far over the limit. Then you either keep paying or find a safe way to move everything out.

Photos Backup is that way out:

1. **Download** the photos and videos that use your storage.
2. **Check** that every file on your drive matches Google's original.
3. **Clear** the saved ones from Google Photos.
4. **Empty the trash** in Google Photos. Items in the trash still count, so your space comes back only after this, or after 30 days. Mail works again once you're back under your limit.

## Why Photos Backup

- **Knows what uses your storage.** It reads Google's own storage record for each item, so photos that count toward your plan are kept apart from unlimited ones.
- **Every file is checked.** Each download is compared with Google's fingerprint (SHA-1) of the original, then read back from your drive once everything is saved.
- **Original files.** Photos and videos are saved as they were uploaded, sorted into folders by year and month. If you download only what uses your storage, they go into one folder, so they're easy to upload again from a phone with unlimited storage. You can turn that off. Live Photo videos and edited versions are saved too.
- **Picks up where it stopped.** Pause, close the app or lose your Wi-Fi, and nothing finished is downloaded twice.
- **Remembers your albums.** `Albums and descriptions.csv` in your backup folder lists the albums and description of each saved photo, and it keeps them after you clear Google Photos.
- **Stays out of the way.** Set a speed limit so downloads don't slow your games, and get a Windows notification when a long job ends or stops.
- **Updates itself.** When a new version is out, the app downloads it and asks before restarting.
- **Nothing extra.** There are no ads or telemetry, and it's free and open source. It talks to Google, and to GitHub to look for updates.

## What it does

<table>
  <tr>
    <td width="50%">
      <h3>Only what uses your storage</h3>
      One click picks just the photos and videos that count toward your Google plan. Unlimited ones stay where they are.
    </td>
    <td width="50%">
      <img src="assets/readme/storage-only.png" alt="The library split into items that use storage, unlimited items and shared items">
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="assets/readme/clear.png" alt="The Clear Google Photos page with previews of the photos about to go to Google's trash">
    </td>
    <td width="50%">
      <h3>Clear Google Photos</h3>
      Once the backup has passed its check, see previews of what will go, then move the saved items to Google's trash. The first time, it moves 5 items at most, so you can look at the result before doing more.
    </td>
  </tr>
</table>

## Safe by design

- **Nothing is deleted unless you ask.** You have to type DELETE, and files go to Google's trash, where you can restore them for 30 days.
- **Only proven files can go.** Each one is read from your drive again right before its Google copy is moved.
- **The rest stays.** Failed files, compressed copies, items that exist only as extra copies and items shared with you are never deleted.
- **Checked updates.** An update must match the fingerprint (SHA-256) GitHub lists for it, or it isn't installed.
- **Your sign-in stays on your PC.** It's encrypted for your Windows account, and the app never sees your password.

**Before you clear anything:** items disappear from your phones and shared albums too, and after 30 days your backup folder may be the only copy. Copy it to a second drive first.

## Install

1. Download `PhotosBackup.exe` from the [latest release](https://github.com/D3MON999/Photos-Backup/releases/latest).
2. Run it. Windows may show an unknown publisher warning because the app has no paid certificate, so choose **More info**, then **Run anyway**.
3. Follow the sign-in steps, pick a folder with enough free space, and scan your library.

You'll need 64-bit Windows 10 or 11. The app opens in Microsoft Edge, which Windows already has.

<details>
<summary>How signing in works</summary>
<br>
<p>Google has no official way for apps to download a whole library in original quality, so Photos Backup signs in the way the Android app does. You sign in on Google's page in your own browser, then copy one value called <code>oauth_token</code> into the app. It works once.</p>
<p>The optional browser helper does the copying for you in Edge or Chrome. It's a small extension in the <a href="extension">extension</a> folder that you add yourself. It can only read cookies from accounts.google.com, runs only when you click it, and sends the value only to the app on your PC. You can remove it once you're signed in.</p>
<p>Treat that value like a password and never share it. You can end the app's access any time under <b>Your devices</b> in your Google Account.</p>
<img src="assets/readme/sign-in.png" alt="The three sign-in steps">
</details>

## Good to know

- Photos Backup isn't made or approved by Google. It uses a private Google service that can change without notice, and Google may limit accounts that use unofficial apps. Use it at your own risk.
- Album names and descriptions go into a spreadsheet, not into the photo files. Locked Folder items aren't backed up.
- This is the first release. Keep a second copy of anything you can't replace.

## Build it yourself

With Python installed, run `build.cmd`. The finished app is saved in `dist`. To run the tests, which use a fake Google and never touch a real account, use `.venv\Scripts\python test_app.py`.

## License

Photos Backup is free and open source under the [GPL-3.0 license](LICENSE). You can use, change and share it, and anything you release from it must stay open source under the same license. It uses [gpmc](https://github.com/xob0t/gpmc) by xob0t to talk to Google Photos; see the [third-party notices](THIRD-PARTY-NOTICES.md).

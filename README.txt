FREE VPN for Windows
====================

A small app that connects your PC to free public VPN servers in other
countries, so you can unblock websites and hide your real IP address.

  * Servers: VPN Gate (www.vpngate.net), a free research project at the
    University of Tsukuba, Japan. Volunteers around the world run the servers.
  * Connection: made by OpenVPN, the free and official open-source VPN client.
  * No account, no sign-up, no payment.


SETUP (one time, about 5 minutes)
---------------------------------

1. Install OpenVPN (free)
   https://openvpn.net/community-downloads/
   Download the Windows 64-bit installer (the .msi file) and run it with the
   default options. You do NOT need an OpenVPN account.

2. Download FreeVPN.exe:
   https://poseidondream.github.io/VPN-Poseidon/#windows

3. Put FreeVPN.exe somewhere permanent, e.g. in your Documents folder.


USING IT
--------

1. Double-click FreeVPN.exe.
2. Windows asks "Do you want to allow this app to make changes?". Click Yes.
   A VPN needs this permission to send your internet traffic through the
   tunnel.
3. At the bottom of the window, choose what should use the VPN (see the next
   section) and click the orange Connect button. It picks the closest server.
   To choose a country yourself, click its dot on the map, or click the
   country's name at the bottom left and pick one from the list.
4. The card at the top left says "Connected" when it's on, and the map shows
   a line from you to the server.
5. Click Disconnect when you're done.

The numbers on the map are pings: how long a signal takes to get there and
back. Lower is faster. Point at a dot to see the country's name; double-click
it to connect there straight away.


EVERYTHING OR DISCORD ONLY
--------------------------
The switch at the bottom, next to the Connect button, has two settings:

  Everything    All of your internet goes through the VPN. "Your IP address"
                shows the VPN's address. Games will be slow, because their
                traffic travels to the VPN's country and back.

  Discord only  Only Discord goes through the VPN. Games and everything else
                keep using your normal connection at full speed, and keep
                your normal IP address (so "Your IP address" does not change).

You can flip the switch while connected; the app reconnects to the same
server the other way.

"Discord only" never uses a server in a country that blocks Discord or its
voice calls, because Discord wouldn't work there either. Those servers are
hidden while it is on: Cambodia, China, Iran, Jordan, North Korea, Oman,
Russia, Turkey and the United Arab Emirates (checked in December 2026). In
"Everything" you can still use them. If you were on one of them, flipping the
switch to "Discord only" moves you to the closest other server.

Some servers connect fine but can't reach Discord. Before it says "Connected",
"Discord only" asks Discord for an answer through the server. If there is
none, it goes on to the next server by itself, and tries that one last for a
day.

After connecting in "Discord only" for the first time, close Discord
completely (also right-click its icon next to the clock and choose Quit) and
open it again, so it picks up the new route.


START WITH WINDOWS
------------------
In Settings (top right), switch on "Start Free VPN when Windows starts".
From then on Free VPN opens by itself as soon as you sign in. Windows
doesn't ask for permission each time.

To have it connect by itself too, also switch on "Connect automatically when
Free VPN opens". It uses the location and mode (Everything or Discord only)
you picked last time: pick "Discord only" once, and it starts that way every
time. Right after sign-in it waits for the internet to come up before
connecting.

If you open Free VPN again while it's already running, the window that's
already running comes back instead of a second copy starting.

If you move FreeVPN.exe, open the app once from its new place, and it
updates itself. To turn it off, switch it off in Settings again.

Behind the scenes this is a Windows Task Scheduler task called
"FreeVPN-Autostart". That's the standard way to start an app that needs
administrator rights at sign-in without a permission prompt.


THE X BUTTON AND THE ICON NEXT TO THE CLOCK
-------------------------------------------
Clicking X asks what you want:
  * Keep running : the window goes away, the VPN stays on, and Free VPN waits
                   in the icons next to the clock (a round power symbol;
                   Windows may tuck it under the little ^ arrow).
  * Quit         : disconnects and closes the app.
  * Cancel       : does nothing.

The icon's color shows the state: green = connected, orange = connecting,
red = a problem, grey = not connected. Click it to open Free VPN.
Right-click it for Connect / Disconnect and Quit.

Prefer the taskbar and Alt+Tab? In Settings, switch off "Hide next to the
clock when kept running"; "Keep running" then minimizes to the taskbar.

To always see the icon: Windows Settings > Personalization > Taskbar >
Other system tray icons, and switch on "FreeVPN".


IF THE CONNECTION DROPS
-----------------------
Free VPN reconnects by itself: first to the same server, and if that one is
gone, or has dropped the connection 3 times in half an hour, to another.
Some servers keep the connection up but stop passing things on. So while
you're connected, Free VPN checks every 30 seconds that Discord (or, with
"Everything", the internet) still answers, and changes to another server if
it doesn't.

In "Discord only" mode it also keeps a backup server ready: it stays
connected to a second server, and if the first one stops working, Discord
goes on through the second within a few seconds. (A call can still skip for a
moment, because Discord sees you come from another address.) For this,
Free VPN adds a network adapter called "Free VPN backup" to Windows. You can
switch it off in Settings. To take the adapter out as well, open Command
Prompt as administrator and run:
  "C:\Program Files\OpenVPN\bin\tapctl.exe" delete "Free VPN backup"

If that doesn't work it waits a little longer each time (a few seconds, then
up to 2 minutes) and keeps trying. While it waits, the button shows
"Cancel": press it to stop. When the window is hidden, a notification tells
you the connection was lost and when it's back. If your PC itself has no
internet (Wi-Fi off, just woken up), it reconnects as soon as it's back.

Switch it off in Settings: "Reconnect automatically if the connection drops".

Tips
  * "Server list" (top right) shows every server. Double-click one to
    connect to it. "Back to map", or a second click on "Server list", closes
    it again.
  * "Closest server" picks the server with the lowest ping from your
    computer. The app pings every server when the list loads, and the closest
    are on top. (VPN Gate's own ping numbers aren't measured from your
    computer, so the app doesn't use them.)
  * Most servers are volunteers' home PCs, which come and go. The university
    that runs VPN Gate has its own servers in Japan (public-vpn-...), and
    those stay up, so Connect prefers them: they count as 60 ms closer.
  * Servers that worked for you are marked with a star in the list, and
    Connect prefers them: they count as 30 ms closer (the last 5 are
    remembered).
  * Click a column heading (Ping, Speed, ...) to sort by it.
  * If a server doesn't work, the app tries the next one automatically (up to
    5). Volunteer servers come and go, so the list is loaded again by itself
        every hour; "Refresh list" does it right away.
  * "Settings" (top right) has the options, each with an explanation.
    "Prevent DNS leaks" (on by default) makes website lookups go through the
    VPN in "Everything" mode, so your internet provider can't see which sites
    you visit.
  * "Dark look" in Settings shows the map at night, with darker colors.


ON YOUR PHONE
-------------
Open https://poseidondream.github.io/VPN-Poseidon/ on your phone.
Android: there's a Free VPN app (with "Discord only" too): tap "Download for
Android" and follow the steps on the page.
iPhone: follow the three iPhone steps (it uses the free "OpenVPN Connect" app).
On a computer, that page has a QR code: scan it with your phone to open it there.


UPDATES
-------
Free VPN updates itself. It looks for a new version when it opens and twice
a day while it runs. When there is one, a light blue card on the map
counts down 15 seconds, then Free VPN installs it by itself: it closes, opens
again a few seconds later, and reconnects if you were connected. If it was
hidden next to the clock, it stays there and a pop-up says it was updated.
"Update now" installs it straight away, "Not now" waits until the next check,
and "What's new" shows what changed.

If an update ever can't be installed, Free VPN says so and doesn't try that
version again by itself: click "Update now" to try again.

To install updates only when you choose, switch off "Update automatically" in
Settings. Then Free VPN doesn't look for them by itself; "Check now", right
below it, finds a new version and offers "Update now".

Updates come only from the releases of this project on GitHub:
https://github.com/PoseidonDream/VPN-Poseidon/releases


TROUBLESHOOTING
---------------
"One more step: install OpenVPN"
    Install OpenVPN (step 1 of SETUP above), then click "Check again".

"Couldn't connect" / "The server didn't answer"
    Volunteer servers are often busy or offline. Try another country, or
    click "Refresh list" and try again. Some networks (school, work, some
    countries) block VPNs. Servers marked "TCP" usually get through more
    often.

"OpenVPN's network adapter is missing or in use"
    Close any other VPN app. If it still happens, run the OpenVPN installer
    again, choose "Customize", and make sure "TAP-Windows6" is selected.

Connected, but websites don't load ("Everything" mode)
    Switch off "Prevent DNS leaks" in Settings and connect again, or try a
    different server.

"Discord only" is on, but Discord doesn't load or voice doesn't connect
    1. Close Discord completely (also from the icons next to the clock) and
       open it again.
    2. Try another country, for example Japan: click the country's name next
       to the flag, at the bottom.
    3. If it still fails, open "Log", click "Copy log", and send it to
       whoever is helping you. The lines that start with "Discord-only:"
       show what was set up.

Discord can't be reached at all after a crash or power cut
    Start Free VPN once. "Discord only" adds a Windows setting while it is
    on and removes it when you disconnect; if the PC lost power in between,
    the app removes it the next time it starts.

Anything else
    Click "Log" (top right) to see exactly what OpenVPN is doing.
    "Copy log" copies it so you can search for the error or ask for help.
    The last days are in log.txt in the folder %APPDATA%\FreeVPN.


PRIVACY, HONESTLY
-----------------
Good for: unblocking websites and services, getting around network blocks,
hiding your IP address from the websites you visit.

Not good for: anything where your safety depends on privacy. Volunteers run
most of the VPN Gate servers, and VPN Gate keeps records (who connected, when,
and to which sites) for 3 months or more. Never use these servers for
anything illegal. Don't log in to banking or similar sites while connected
unless the site uses https (the padlock in your browser).

What this app sends where:
  * www.vpngate.net : downloads the public server list.
  * api.github.com / github.com : looks for, and downloads, new versions of
    Free VPN (see UPDATES).
  * api.ipify.org : asks "what is my IP?" to show your IP before and after
    connecting.
  * In "Discord only" mode: public DNS servers (1.0.0.1 and 8.8.4.4) are
    asked, through the VPN, for the addresses of Discord's servers.
  * 1.1.1.1, 8.8.8.8, msftconnecttest.com or google.com : one of them is
    contacted while reconnecting, to see if your PC is online, and every
    30 seconds while "Everything" is connected, to see if the VPN still works.
  * discord.com : in "Discord only" mode, asked every 30 seconds through the VPN
    whether it still answers, and every minute through the backup server.
  * Settings, the last server list and the log are saved in %APPDATA%\FreeVPN.
    Nothing else is collected or sent anywhere.

What "Discord only" changes on your PC while it is on (all undone when you
disconnect):
  * Routes that send Discord's server addresses through the VPN.
  * One Windows DNS rule (named "FreeVPN") so that Discord's names are looked
    up through the VPN.

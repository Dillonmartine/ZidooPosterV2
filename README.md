# Zidoo Poster Display

A movie poster screen for a home theater with a [Zidoo](https://www.zidoo.tv) media player. It shows posters from the player's Home Theater library, switches to the movie that is playing, and lets guests pick, vote for and schedule movies from their phone.

It is an independent hobby project, not made or endorsed by Zidoo, Control4, TMDB, OMDb or Rotten Tomatoes.

## What it does

- **Posters** of recently added movies, with rating, runtime, score and format badges (4K, HDR, Atmos). A poster does not repeat until the others have had a turn.
- **Now playing**, with progress and the end time.
- **Two styles**, modern and lobby lightbox, upright or rotated.
- **Trailers** from YouTube between posters, with a time and age limit.
- **Phone page** at `/movies`, with a QR code on the screen: browse by genre, format or decade, search, vote, play.
- **Schedule**: plan showings ahead. They are announced between posters and take over the screen, with a countdown, on the day.
- **Control4** (optional): start movies through the [Zidoo movie driver](https://github.com/Dillonmartine/C4-ZidooPlayer), so the room turns on first.
- Keeps the last poster up, with a small note, when the player is off.

Made for a Raspberry Pi 3 or better showing one full-screen browser page. The service itself runs in Docker on any machine on the same network.

## Requirements

- A Zidoo player with Home Theater 5 and its library set up. Developed with a Z9X Pro and Home Theater 5.0.65; other versions may answer differently.
- Docker with Compose.

## Install

```bash
git clone https://github.com/Dillonmartine/ZidooPosterV2.git
cd ZidooPosterV2
```

Set `ZIDOO_HOST` in `compose/zidooposterv2.yml` to your player's address, such as `192.168.1.50:9529`, then:

```bash
docker build -t zidooposterv2:latest .
docker compose -f compose/zidooposterv2.yml up -d
```

Open `http://<server>:8080` on the poster screen. Use the server's address and not `localhost`, because the QR code points phones to the address the screen uses. To have it use a DNS name instead, set **Address in the QR code** at `/config`.

To update:

```bash
git pull
docker build -t zidooposterv2:latest .
docker compose -f compose/zidooposterv2.yml up -d
```

## Pages

| Page | For |
|---|---|
| `/` | The poster screen. `?style=lightbox` and `?rotate=90` override the settings for one screen |
| `/movies` | Phones: browse, vote, play, schedule |
| `/config` | All settings |
| `/trailers` | Which trailers were found |
| `/stats` | Frame rate and graphics of the screen, to find stutter |
| `/playing` | What the player reports, to find out why a movie is not recognized |

## Settings

Change them at `/config`; they are kept in the `/data` volume. Each can also be given a starting value in the compose file, under the upper-case names in `settings.py`.

- **Critics score:** needs a free [OMDb](https://www.omdbapi.com) API key. Without one, the score from the Zidoo library is shown. To show a logo of your own beside it, add `static/score-logo.svg`, `.png` or `.webp` and rebuild.
- **PIN:** asked for before a phone can play a movie, change the schedule or clear votes.
- **`CONFIG_PASSWORD`:** set it in the compose file to protect the settings page.

## Security

This is meant for a home network. Do not open port 8080 to the internet: there is no encryption, and without a PIN anyone who can open the page can start movies. Keys and the PIN are stored in the `/data` volume and are never sent to the browser.

## Notes

- The Zidoo API is not officially documented. The [Z-Keeper guide](https://z-keeper.com/learn/ht5-api-guide) was a great help.
- Movie details and posters come from the player's own library.

## License

[MIT](LICENSE). The Sofia Sans fonts are under the [SIL Open Font License](static/fonts/OFL.txt).

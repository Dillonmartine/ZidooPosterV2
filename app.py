import os
import secrets
import requests
from PIL import Image
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import asyncio
import uvicorn

# --- Configuration ---
#CINEMA_TITLE = "Martine Cinemas"
CINEMA_TITLE=os.environ["THEATER_NAME"].strip('\'').strip('"')
zidoohost = os.environ["ZIDOO_HOST"].strip('\'').strip('"')
if os.getenv("REFRESH_TIME") is None or int(os.environ["REFRESH_TIME"]) <=0:
    REFRESH_INTERVAL = 10
else:
    REFRESH_INTERVAL= int(os.environ["REFRESH_TIME"])
#zidoohost = "192.168.1.24:9529"  # replace with your host

currentposterid = None
currentposterfile = None
playstatus = 0
intduration = 0
intcurrentposition = 0
strmoviedetails = ""

# --- FastAPI App ---
app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
os.makedirs("static", exist_ok=True)

# --- HTML Template ---
html_page_template = """
<!DOCTYPE html>
<html>
<head>
    <title>{CINEMA_TITLE}</title>
    <style>
       html, body {{
           margin:0; padding:0; height:100%; width:100%;
           font-family:'Helvetica Neue', Helvetica, Arial, sans-serif;
           background:linear-gradient(to bottom, #0b0c10, #1f2833);
           color:#f5f5f5;
       }}
       body {{
           display: flex;
           flex-direction: column;
           height: 100vh;
           width: 100vw;
           overflow: hidden;
       }}
       header {{
           flex-shrink: 0;
           text-align: center;
           padding: 5px 0;
       }}
       h1 {{
             font-size: clamp(2rem, 5vw, 4rem);
    font-weight: 900;
    letter-spacing: 2px;
    text-transform: uppercase;
    color: #ffffff; /* white text */
    margin: 0;
    border: 2px solid #ffffff; /* simple white border */
    border-radius: 10px;
    padding: 0.2em 0.5em;
    text-shadow: none; /* remove glow */
    animation: none; /* remove any pulsing */
       }}

   
       #status-text {{
            font-size: clamp(1.2rem, 2vw, 2rem);
            color: #ffc107;
            margin-top: 15px;
            margin-bottom: 15px;
            text-shadow: 1px 1px 5px rgba(0,0,0,0.5);
            font-family: 'Brush Script MT', cursive;
            font-style: italic; 
       }}
       #poster-section {{
           flex-grow: 1;
           display: flex;
           justify-content: center;
           align-items: center;
           padding-top: 20px;
           padding-bottom: 40px;
           min-height: 0;
           position: relative;
       }}
       .poster {{
           position: absolute;
           max-width: 100%;
           max-height: calc(100vh - 250px);
           object-fit: contain;
           border: 5px solid #ffffff; /* changed to white */
           border-radius: 10px;
           box-shadow: 0 0 20px #ffffff, 0 0 40px #ffffff, 0 0 60px #ffffff;
           opacity: 0;
           transition: opacity 1.5s ease-in-out;
       }}
       #progress-container {{
           position: absolute;
           bottom: -10px;
           left: 50%;
           transform: translateX(-50%);
           height: 20px;
           background-color: rgba(255,255,255,0.2);
           border-radius: 10px;
           overflow: hidden;
           display: none;
           width: 80%;
           max-width: 1000px;
       }}
       #progress-bar {{
           width: 0%;
           height: 100%;
           background: linear-gradient(90deg, #00ffff, #00ff6a);
           transition: width 0.1s linear;
       }}
       #details-container {{
           position: relative;
           text-align: center;
           margin-top: 10px;
           height: 2em;
       }}
       .movie-details {{
           position: absolute;
           top: 0; left: 50%;
           transform: translateX(-50%);
           font-size: clamp(1.2rem, 2vw, 1.8rem);
           color:#f5f5f5;
           text-shadow:1px 1px 5px rgba(0,0,0,0.5);
           opacity: 0;
           transition: opacity 1.5s ease-in-out;
           white-space: nowrap;
       }}
    </style>
</head>
<body>
  <header>
      <h1>{CINEMA_TITLE}</h1>
      <div id="status-text"></div>
  </header>

  <div id="poster-section">
      <img id="photo1" class="poster" src="" />
      <img id="photo2" class="poster" src="" />
      <div id="progress-container">
          <div id="progress-bar"></div>
      </div>
  </div>

  <div id="details-container">
      <div id="details1" class="movie-details"></div>
      <div id="details2" class="movie-details"></div>
  </div>

  <script>
    let ws;
    let reconnectInterval = 3000;
    let lastProgress = 0;
    let lastDuration = 0;
    let lastTimestamp = Date.now();
    let showProgress = false;
    let currentImg = 1;
    let currentDetails = 1;

    function connectWebSocket() {{
        const protocol = location.protocol === "https:" ? "wss" : "ws";
        ws = new WebSocket(protocol + "://" + location.host + "/ws");

        ws.onopen = () => console.log("WebSocket connected");
        ws.onclose = () => {{
            console.log("WebSocket disconnected, retrying in 3s...");
            setTimeout(connectWebSocket, reconnectInterval);
        }};

        ws.onmessage = (event) => {{
            const data = JSON.parse(event.data);
            const statusText = document.getElementById("status-text");
            const progressContainer = document.getElementById("progress-container");

            statusText.textContent = data.status_text;
            showProgress = data.show_progress;
            lastProgress = data.progress;
            lastDuration = data.duration;
            lastTimestamp = Date.now();
            progressContainer.style.display = showProgress ? "block" : "none";

            // --- Poster fade ---
            if(data.filename){{
                const img1 = document.getElementById("photo1");
                const img2 = document.getElementById("photo2");
                let nextImg, currentVisible;
                if(currentImg === 1){{ nextImg = img2; currentVisible = img1; currentImg = 2; }}
                else {{ nextImg = img1; currentVisible = img2; currentImg = 1; }}

                if(nextImg.src !== data.filename){{
                    nextImg.style.opacity = 0;
                    const newImage = new Image();
                    newImage.src = data.filename + "?" + new Date().getTime();
                    newImage.onload = () => {{
                        nextImg.src = newImage.src;
                        nextImg.style.opacity = 1;
                        currentVisible.style.opacity = 0;

                        const posterWidth = nextImg.getBoundingClientRect().width;
                        progressContainer.style.width = posterWidth + "px";

                        // --- Fade details in sync with poster ---
                        const details1 = document.getElementById("details1");
                        const details2 = document.getElementById("details2");
                        let nextDetails, currentVisibleDetails;
                        if(currentDetails === 1){{ nextDetails = details2; currentVisibleDetails = details1; currentDetails = 2; }}
                        else {{ nextDetails = details1; currentVisibleDetails = details2; currentDetails = 1; }}

                        nextDetails.textContent = data.description || "";
                        nextDetails.style.opacity = 0;
                        setTimeout(() => {{
                            nextDetails.style.opacity = 1;
                            currentVisibleDetails.style.opacity = 0;
                        }}, 50);
                    }};
                }}
            }}
        }};
    }}

    connectWebSocket();

    setInterval(() => {{
        if(showProgress && lastDuration > 0){{
            const progressBar = document.getElementById("progress-bar");
            const elapsed = (Date.now() - lastTimestamp)/1000;
            let currentProgress = lastProgress + (elapsed / lastDuration);
            if(currentProgress > 1) currentProgress = 1;
            progressBar.style.width = (currentProgress * 100) + "%";
        }}
    }}, 100);
  </script>
</body>
</html>
"""




# --- WebSocket clients ---
clients = []

# --- Utility Functions ---
def fetch_random_posters():
    global currentposterid, currentposterfile, zidoohost
    try:
        response = requests.get(f"http://{zidoohost}/Poster/v2/getAggregations?type=9&start=0&count=20")
        if response.status_code == 200:
            posterid = [movie["id"] for movie in response.json().get("array", [])]
            randomposter = secrets.choice(posterid)
            if currentposterid == randomposter:
                return
            currentposterid = randomposter
            url = f"http://{zidoohost}/Poster/v2/getPoster?id={randomposter}&w=1000&h=1500"
            r = requests.get(url, stream=True)
            if "status" not in str(r.content):
                if currentposterfile and os.path.exists(currentposterfile):
                    os.remove(currentposterfile)
                currentposterfile = "static/poster.jpg"
                with open(currentposterfile, 'wb') as f:
                    for chunk in r.iter_content(1024):
                        f.write(chunk)
                poster = Image.open(currentposterfile)
                poster.save(currentposterfile, optimize=True, quality=90)
    except Exception as e:
        print("Error fetching random poster:", e)

def get_moviedetails():
    global currentposterid, strmoviedetails, zidoohost
    try:
        r = requests.get(f"http://{zidoohost}/Poster/v2/getDetail?id={currentposterid}")
        agg = r.json()["aggregation"]["aggregation"]
        rating = agg.get("certification","")
        runtime = agg.get("runtime","")
        release = agg.get("releaseDate","")
        strmoviedetails = f"Rated: {rating}, Runtime: {runtime}M, Release Date: {release}"
    except:
        strmoviedetails = ""

def get_status():
    global playstatus,intduration,intcurrentposition,currentposterid,currentposterfile,strmoviedetails
    try:
        r = requests.get(f"http://{zidoohost}/VideoPlay/getPlayStatus")
        data = r.json()
        if data.get("status") == 200:
            playstatus = 1
            intduration = data["video"]["duration"]
            intcurrentposition = data["video"]["currentPosition"]
            title = data["video"]["title"]

            resp_movie = requests.get(f"http://{zidoohost}/Poster/v2/searchAggregation?q={title}&type=1&start=0&count=1")
            nowplayingid = resp_movie.json()["movies"][0]["aggregation"]["id"]
            if currentposterid != nowplayingid:
                currentposterid = nowplayingid
                url = f"http://{zidoohost}/Poster/v2/getPoster?id={nowplayingid}&w=1000&h=1500"
                r = requests.get(url, stream=True)
                if "status" not in str(r.content):
                    if currentposterfile and os.path.exists(currentposterfile):
                        os.remove(currentposterfile)
                    currentposterfile = "static/poster.jpg"
                    with open(currentposterfile,'wb') as f:
                        for chunk in r.iter_content(1024):
                            f.write(chunk)
                    poster = Image.open(currentposterfile)
                    poster.save(currentposterfile,optimize=True,quality=90)
            get_moviedetails()
        else:
            playstatus = 0
            fetch_random_posters()
            get_moviedetails()

    except:
        playstatus = 0
        fetch_random_posters()
        get_moviedetails()
        #strmoviedetails = ""

# --- Routes ---
@app.get("/")
async def get():
    return HTMLResponse(html_page_template.format(CINEMA_TITLE=CINEMA_TITLE, REFRESH_INTERVAL=REFRESH_INTERVAL))

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    clients.append(websocket)
    try:
        while True:
            get_status()
            progress = (intcurrentposition/intduration) if playstatus and intduration>0 else 0
            show_progress = playstatus==1
            data = {
                "filename": currentposterfile,
                "description": strmoviedetails,
                "progress": progress,
                "duration": intduration,
                "show_progress": show_progress,
                "status_text": "Now Playing" if playstatus else "Recently Added"
            }
            await websocket.send_json(data)
            await asyncio.sleep(REFRESH_INTERVAL)
    except WebSocketDisconnect:
        clients.remove(websocket)

# ========== IDE-friendly runner (no reload mode) ==========
if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        reload=False,
        log_level="debug"
    )


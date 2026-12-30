**English** | [Português (Brasil)](README.pt-BR.md)

# PinLocal

A Pinterest feed that learns your taste and runs on your own computer. No Pinterest account, no ads, and everything you like or save stays in a folder on your PC.

- **Learns from the images**: a local neural network compares each picture with the ones you liked and rejected. It starts working after two likes.
- **Hides AI-generated images** with two other local networks, the same ones used by [Peneira](https://github.com/batatinhafcbatatinha-pixel/peneira).
- **Collections are real folders** with the full-size images and videos.
- **No repeats**: anything you saved, or a copy of it, doesn't come back.
- **Works on your phone** over the same Wi-Fi, with a QR code.
- **Reddit** as an optional second source.

## Run

You need Windows and [Python](https://www.python.org/downloads/) 3.11 or newer.

1. Download this repository (**Code > Download ZIP**) and unzip it.
2. Double-click `iniciar.bat`. The first run downloads about 200 MB of models.
3. The app opens at `http://127.0.0.1:8765`. Pick a few topics and start liking.

The interface is in Portuguese. There's a [detailed guide](LEIA-ME.md), also in Portuguese, on how the ranking works and how to connect Reddit.

## Good to know

- `iniciar.bat` opens the app to your whole Wi-Fi network, without a password. Run `python server.py` to keep it on this PC only.
- It uses Pinterest's unofficial internal endpoints, so it can stop working at any time and may go against their terms. It's for personal use.
- The Reddit option uses your browser session, through the extension in `chrome-extension`. The cookies stay in `data/`, so never share that folder.
- The AI filter makes mistakes. You can undo it on any image.

## License

The two AI-detection networks are by [s-gehring](https://github.com/s-gehring/ai-watermark-addon) and are [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/): non-commercial use only. They are downloaded on the first run and aren't part of this repository.

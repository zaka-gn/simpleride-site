# SimpleRide — responsive ride-booking MVP

## Current demo

- Responsive French/English web interface for desktop and mobile.
- Multi-city selector, editable route and Leaflet/OSM map picker.
- Fare adjustment, vehicle selection, and cash/card choice (card is simulation only).
- Demo phone OTP, rider trip list, driver request board, driver counter-offers, rider acceptance, trip status updates, and cancellation.
- SQLite-backed local API. The database is stored one directory above this web root so it is not served as a public static file.

## Run locally

```bash
python server.py
```

Open `http://localhost:4173`. In demo mode, request an OTP and enter **123456**. This is intentionally a test code; no SMS is sent. Two browser profiles (or two different phone numbers) can be used to test the rider and driver flows.

## Not production-ready yet

This is a functional MVP/demo, not a live ride-hailing launch. Before production, the project needs a real SMS/OTP provider, a Moroccan merchant gateway for card payments, production hosting and HTTPS, robust authentication/rate limits, driver identity/document verification, support and incident workflows, privacy/terms and regulatory review, and a licensed production map/routing/geocoding setup. Card selections in this demo never charge a card. The map uses OpenStreetMap tiles and the selected points are stored as coordinates; address search and turn-by-turn routing are not configured.

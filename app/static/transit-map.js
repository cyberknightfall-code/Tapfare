(() => {
  const element = (id) => document.getElementById(id);
  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const button = (label, action) => {
    const node = make("button", label, "button secondary");
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  };

  let leafletPromise;
  function loadLeaflet() {
    if (leafletPromise) return leafletPromise;
    leafletPromise = Promise.all([
      new Promise((resolve, reject) => {
        const link = make("link");
        link.rel = "stylesheet";
        link.href = "/static/leaflet/leaflet.css";
        link.onload = resolve;
        link.onerror = () => { link.remove(); reject(new Error("Map styles could not load.")); };
        document.head.append(link);
      }),
      new Promise((resolve, reject) => {
        if (window.L) { resolve(); return; }
        const script = make("script");
        script.src = "/static/leaflet/leaflet.js";
        script.onload = resolve;
        script.onerror = () => { script.remove(); reject(new Error("Map could not load.")); };
        document.head.append(script);
      })
    ]).catch((error) => { leafletPromise = null; throw error; });
    return leafletPromise;
  }

  let visible = false, generation = 0, pollTimer = null, map = null;
  let latest = { buses: [], stops: [], routes: [], live_ttl_seconds: 90 };
  let fitted = false, stopSignature = "", listSignature = "", lastSuccess = 0;
  const busMarkers = new Map();
  let stopLayer = null;
  const busSvg = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="4" y="3" width="16" height="15" rx="3"/><path d="M4 11h16M8 18v2M16 18v2"/><circle cx="8.5" cy="14.5" r="1"/><circle cx="15.5" cy="14.5" r="1"/></svg>';
  const filter = element("transit-route-filter");
  const status = element("transit-map-status");
  const myLocationButton = element("transit-my-location");
  const fitLocationsButton = element("transit-fit-locations");
  const stopLocationButton = element("transit-stop-location");
  const locationStatus = element("transit-location-status");
  let locationWatch = null, locationGeneration = 0, myPosition = null;
  let myMarker = null, accuracyCircle = null, fitOnLocation = false, fitWhenBusesArrive = false;

  function updateMyMarker() {
    if (!map || !myPosition) return;
    const point = [myPosition.lat, myPosition.lng];
    if (!myMarker) {
      myMarker = L.circleMarker(point, {
        radius: 9, color: "#ffffff", weight: 3, fillColor: "#1684ed", fillOpacity: 1
      }).addTo(map);
      myMarker.bindPopup(popup("Your location", "Shown only on this device."));
      accuracyCircle = L.circle(point, {
        radius: myPosition.accuracy, color: "#1684ed", weight: 1, fillColor: "#1684ed", fillOpacity: 0.12,
        interactive: false
      }).addTo(map);
      myMarker.bringToFront();
    } else {
      myMarker.setLatLng(point);
      accuracyCircle.setLatLng(point).setRadius(myPosition.accuracy);
    }
    if (fitOnLocation) {
      fitOnLocation = false;
      fitLocations();
    }
  }
  function fitLocations() {
    if (!map || !myPosition) return;
    const buses = freshBuses();
    const points = [[myPosition.lat, myPosition.lng], ...buses.map((bus) => [bus.lat, bus.lng])];
    fitWhenBusesArrive = buses.length === 0;
    if (points.length === 1) map.setView(points[0], 15);
    else map.fitBounds(points, { padding: [36, 36], maxZoom: 15 });
    fitted = true;
  }
  function stopMyLocation(message = "Location display stopped.", recenter = true) {
    locationGeneration++;
    if (locationWatch !== null && navigator.geolocation) navigator.geolocation.clearWatch(locationWatch);
    locationWatch = null;
    myPosition = null;
    fitOnLocation = false;
    fitWhenBusesArrive = false;
    if (myMarker) myMarker.remove();
    if (accuracyCircle) accuracyCircle.remove();
    myMarker = null;
    accuracyCircle = null;
    myLocationButton.textContent = "Show my location";
    fitLocationsButton.hidden = true;
    stopLocationButton.hidden = true;
    locationStatus.textContent = message;
    if (recenter && map) {
      const points = [...freshBuses(), ...latest.stops.filter((stop) => !filter.value || stop.route_name === filter.value)]
        .map((item) => [item.lat, item.lng]);
      if (points.length) map.fitBounds(points, { padding: [32, 32], maxZoom: 15 });
      else map.setView([7.4, 125.85], 9);
    }
  }
  myLocationButton.addEventListener("click", () => {
    if (myPosition) {
      if (map) map.setView([myPosition.lat, myPosition.lng], Math.max(map.getZoom(), 15));
      else fitOnLocation = true;
      return;
    }
    if (locationWatch !== null) return;
    if (!window.isSecureContext || !navigator.geolocation) {
      locationStatus.textContent = "Location requires a supported browser on HTTPS or localhost.";
      return;
    }
    const version = ++locationGeneration;
    locationStatus.textContent = "Waiting for location permission and GPS…";
    stopLocationButton.hidden = false;
    locationWatch = navigator.geolocation.watchPosition((position) => {
      if (version !== locationGeneration || !visible) return;
      const first = !myPosition;
      myPosition = {
        lat: position.coords.latitude, lng: position.coords.longitude, accuracy: position.coords.accuracy
      };
      if (first) {
        fitOnLocation = true;
        myLocationButton.textContent = "Center on me";
        fitLocationsButton.hidden = false;
        locationStatus.textContent = "Your position is the blue dot. The shaded area shows GPS accuracy.";
      }
      updateMyMarker();
    }, (error) => {
      if (version !== locationGeneration) return;
      if (error.code === 1) stopMyLocation("Location permission was denied. You can still see buses on the map.", false);
      else {
        myPosition = null;
        if (myMarker) myMarker.remove();
        if (accuracyCircle) accuracyCircle.remove();
        myMarker = null;
        accuracyCircle = null;
        myLocationButton.textContent = "Waiting for GPS";
        fitLocationsButton.hidden = true;
        locationStatus.textContent = "GPS is temporarily unavailable. Waiting for an updated position.";
      }
    }, { enableHighAccuracy: true, maximumAge: 10000, timeout: 15000 });
  });
  fitLocationsButton.addEventListener("click", fitLocations);
  stopLocationButton.addEventListener("click", () => stopMyLocation());

  function updateRouteOptions(select, routes, placeholder) {
    const signature = JSON.stringify(routes);
    if (select.dataset.routes === signature) return;
    const previous = select.value;
    select.replaceChildren(new Option(placeholder, ""));
    routes.forEach((route) => select.add(new Option(route, route)));
    if (routes.includes(previous)) select.value = previous;
    select.dataset.routes = signature;
  }
  function popup(title, detail) {
    const node = make("div");
    node.append(make("strong", title), make("p", detail));
    return node;
  }
  function freshBuses() {
    const cutoff = Date.now() / 1000 - latest.live_ttl_seconds;
    return latest.buses.filter((bus) => bus.updated_at >= cutoff && (!filter.value || bus.route_name === filter.value));
  }
  function moveMarker(record, lat, lng) {
    if (record.lat === lat && record.lng === lng) return;
    record.lat = lat;
    record.lng = lng;
    if (record.animation) cancelAnimationFrame(record.animation);
    const start = record.marker.getLatLng();
    if (Math.abs(start.lat - lat) + Math.abs(start.lng - lng) > 0.05 ||
        window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      record.marker.setLatLng([lat, lng]);
      return;
    }
    const began = performance.now();
    const step = (now) => {
      const t = Math.min(1, (now - began) / 8000);
      record.marker.setLatLng([start.lat + (lat - start.lat) * t, start.lng + (lng - start.lng) * t]);
      record.animation = t < 1 ? requestAnimationFrame(step) : null;
    };
    record.animation = requestAnimationFrame(step);
  }
  function renderMap() {
    const buses = freshBuses();
    const stops = latest.stops.filter((stop) => !filter.value || stop.route_name === filter.value);
    if (map) {
      const present = new Set(buses.map((bus) => bus.bus_id));
      for (const [id, record] of busMarkers) {
        if (!present.has(id)) {
          if (record.animation) cancelAnimationFrame(record.animation);
          record.marker.remove();
          busMarkers.delete(id);
        }
      }
      buses.forEach((bus) => {
        let record = busMarkers.get(bus.bus_id);
        if (!record) {
          const icon = L.divIcon({ className: "transit-bus-pin", html: "<span>" + busSvg + "</span>", iconSize: [38, 38], iconAnchor: [19, 19] });
          const marker = L.marker([bus.lat, bus.lng], { icon, title: "Bus " + bus.bus_id, keyboard: true }).addTo(map);
          marker.bindPopup(popup("Bus " + bus.bus_id, bus.route_name));
          record = { marker, lat: bus.lat, lng: bus.lng, animation: null };
          busMarkers.set(bus.bus_id, record);
        } else moveMarker(record, bus.lat, bus.lng);
      });
      const signature = JSON.stringify(stops);
      if (signature !== stopSignature) {
        stopLayer.clearLayers();
        stops.forEach((stop) => {
          const icon = L.divIcon({ className: "transit-stop-pin", html: "<span></span>", iconSize: [15, 15], iconAnchor: [7, 7] });
          L.marker([stop.lat, stop.lng], { icon, title: stop.name, keyboard: true })
            .bindPopup(popup(stop.name, stop.route_name)).addTo(stopLayer);
        });
        stopSignature = signature;
      }
      const points = [...buses, ...stops].map((item) => [item.lat, item.lng]);
      if (myPosition && fitWhenBusesArrive && buses.length) fitLocations();
      if (!fitted && points.length) {
        if (myPosition) fitLocations();
        else {
          map.fitBounds(points, { padding: [32, 32], maxZoom: 15 });
          fitted = true;
        }
      }
    }
    const signature = JSON.stringify(buses.map((bus) => [bus.bus_id, bus.route_name]));
    if (signature !== listSignature) {
      const list = element("transit-bus-list");
      list.replaceChildren();
      buses.forEach((bus) => {
        const row = make("div", null, "transit-list-row");
        const label = make("div");
        label.append(make("strong", "Bus " + bus.bus_id), make("small", bus.route_name));
        const actions = make("div", null, "transit-list-actions");
        actions.append(button("Show on map", () => {
          const record = busMarkers.get(bus.bus_id);
          if (map && record) { map.setView(record.marker.getLatLng(), Math.max(map.getZoom(), 14)); record.marker.openPopup(); }
        }));
        const contact = make("a", "Report lost item", "button secondary");
        contact.href = "mailto:jimrudrojas060060@gmail.com?subject=" + encodeURIComponent("Lost item on bus " + bus.bus_id) +
          "&body=" + encodeURIComponent("Bus: " + bus.bus_id + "\nRoute: " + bus.route_name + "\nDate and time: \nItem description: ");
        actions.append(contact);
        row.append(label, actions);
        list.append(row);
      });
      listSignature = signature;
    }
    const stopList = element("transit-rider-stops");
    const stopListSignature = JSON.stringify(stops);
    if (stopList.dataset.signature !== stopListSignature) {
      stopList.replaceChildren();
      stops.forEach((stop) => {
        const row = make("div", null, "transit-list-row");
        row.append(make("strong", stop.name), make("small", stop.route_name));
        stopList.append(row);
      });
      if (!stops.length) stopList.append(make("p", "No stops have been registered for this route.", "muted"));
      stopList.dataset.signature = stopListSignature;
    }
    status.textContent = buses.length
      ? buses.length + " live bus" + (buses.length === 1 ? "" : "es") + " · Updates every 10 seconds"
      : "No live buses for this selection. A driver must start location sharing.";
  }
  async function refreshMap(version) {
    try {
      const data = await request("/api/transit/map");
      if (!visible || version !== generation) return;
      latest = data;
      lastSuccess = Date.now();
      updateRouteOptions(filter, data.routes, "All routes");
      renderMap();
    } catch (error) {
      if (!visible || version !== generation) return;
      if (lastSuccess && Date.now() - lastSuccess > latest.live_ttl_seconds * 1000) {
        latest.buses = [];
        renderMap();
      }
      status.textContent = "Live updates are unavailable. Retrying automatically.";
    }
  }
  function setVisible(show) {
    if (visible === show) return;
    visible = show;
    const version = ++generation;
    if (!show) {
      clearInterval(pollTimer);
      stopMyLocation("Choose Show my location to display your position on the map.", false);
      for (const record of busMarkers.values()) if (record.animation) cancelAnimationFrame(record.animation);
      busMarkers.clear();
      if (map) map.remove();
      map = null; stopLayer = null; fitted = false;
      stopSignature = ""; listSignature = ""; lastSuccess = 0;
      return;
    }
    status.textContent = "Loading bus locations…";
    void refreshMap(version);
    pollTimer = setInterval(() => { void refreshMap(version); }, 10000);
    loadLeaflet().then(() => {
      if (!visible || version !== generation) return;
      map = L.map("transit-map-canvas").setView([7.4, 125.85], 9);
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors · <a href="https://www.openstreetmap.org/fixthemap">Report a map issue</a>'
      }).addTo(map);
      stopLayer = L.layerGroup().addTo(map);
      updateMyMarker();
      renderMap();
    }).catch(() => { if (visible && version === generation) status.textContent = "Map unavailable. Bus and stop lists remain available."; });
  }
  filter.addEventListener("change", () => { fitted = false; renderMap(); });

  let sharingBus = "", shareGeneration = 0, shareTimer = null, inFlight = null;
  const shareButton = element("transit-share-toggle");
  const shareStatus = element("transit-share-status");
  function shareUi() {
    shareButton.textContent = sharingBus ? "Stop sharing location" : "Share live bus location";
    shareButton.setAttribute("aria-pressed", sharingBus ? "true" : "false");
  }
  function getPosition() {
    return new Promise((resolve, reject) => {
      if (!navigator.geolocation) { reject(new Error("GPS is not available on this device.")); return; }
      navigator.geolocation.getCurrentPosition(resolve, reject, { enableHighAccuracy: true, maximumAge: 5000, timeout: 12000 });
    });
  }
  function publish(bus, version) {
    if (inFlight) return inFlight;
    inFlight = (async () => {
      try {
        const position = await getPosition();
        if (version !== shareGeneration || sharingBus !== bus) return;
        await request("/api/transit/location", {
          method: "POST",
          body: JSON.stringify({ bus_id: bus, lat: position.coords.latitude, lng: position.coords.longitude })
        }, true);
        if (version === shareGeneration) shareStatus.textContent = "Live location shared for " + bus + ".";
      } catch (error) {
        if (version === shareGeneration) shareStatus.textContent = "Location update failed. Check GPS and connection. " + (error.message || "");
      } finally {
        inFlight = null;
      }
    })();
    return inFlight;
  }
  async function stopSharing() {
    if (!sharingBus) return;
    const bus = sharingBus;
    sharingBus = "";
    shareGeneration++;
    clearInterval(shareTimer);
    shareUi();
    if (inFlight) await inFlight;
    try {
      await request("/api/transit/location/stop", { method: "POST", body: JSON.stringify({ bus_id: bus }) }, true);
      shareStatus.textContent = "Location sharing stopped.";
    } catch {
      shareStatus.textContent = "Sharing stopped locally. The last position expires within 90 seconds.";
    }
  }
  shareButton.addEventListener("click", async () => {
    if (sharingBus) { await stopSharing(); return; }
    const bus = document.getElementById("vehicle-select").value;
    if (!bus) { shareStatus.textContent = "Select a registered bus first."; return; }
    sharingBus = bus;
    const version = ++shareGeneration;
    shareUi();
    shareStatus.textContent = "Getting GPS location…";
    shareTimer = setInterval(() => { void publish(bus, version); }, 10000);
    await publish(bus, version);
  });

  const stopForm = element("transit-stop-form");
  const stopStatus = element("transit-stop-status");
  function refreshRoutes() {
    const routes = [...new Set(vehicles.map((vehicle) => vehicle.route_name))].sort();
    updateRouteOptions(stopForm.elements.route_name, routes, "Choose a route");
  }
  async function loadStops() {
    try {
      const data = await request("/api/transit/map");
      const list = element("transit-stop-list");
      list.replaceChildren();
      data.stops.forEach((stop) => {
        const row = make("div", null, "transit-list-row");
        const label = make("div");
        label.append(make("strong", stop.name), make("small", stop.route_name + " · Order " + stop.stop_order));
        row.append(label, button("Remove", async () => {
          if (!window.confirm("Remove this route stop?")) return;
          try {
            await request("/api/admin/transit/stops/" + encodeURIComponent(stop.id), { method: "DELETE" }, true);
            await loadStops();
          } catch (error) { stopStatus.textContent = error.message; }
        }));
        list.append(row);
      });
      if (!data.stops.length) list.append(make("p", "No route stops added yet.", "muted"));
    } catch (error) { stopStatus.textContent = error.message; }
  }
  stopForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const fields = new FormData(stopForm);
    try {
      await request("/api/admin/transit/stops", { method: "POST", body: JSON.stringify({
        route_name: fields.get("route_name"), name: fields.get("name"),
        lat: Number(fields.get("lat")), lng: Number(fields.get("lng")), stop_order: Number(fields.get("stop_order"))
      }) }, true);
      stopStatus.textContent = "Route stop added.";
      stopForm.reset();
      await loadStops();
    } catch (error) { stopStatus.textContent = error.message; }
  });
  element("transit-stop-manager")
    ?.addEventListener("toggle", (event) => {
      if (event.currentTarget.open) { refreshRoutes(); void loadStops(); }
    });
  window.TapTransit = { setVisible, stopSharing, refreshRoutes };
  if (!staffPortal && activeRiderView === "map") setVisible(true);
})();

(function () {
  "use strict";

  window.createOsmMapController = function (apiRequest, isOpenAIConfigured, renderInsights) {
    var client = null;
    var data = null;
    var version = 0;
    var busy = false;
    var svgNS = "http://www.w3.org/2000/svg";
    function byId(id) { return document.getElementById(id); }
    function element(tag, attributes, parent) {
      var node = document.createElementNS(svgNS, tag);
      Object.keys(attributes).forEach(function (name) {
        node.setAttribute(name, attributes[name]);
      });
      parent.appendChild(node);
      return node;
    }

    function updateControls() {
      var missingKey = "Set OPENAI_API_KEY on the server and restart it to enable map insights.";
      byId("refreshOsmMapButton").disabled = !client;
      byId("generateOsmInsightsButton").disabled =
        !client || !data || data.coverage === "outside" ||
        !isOpenAIConfigured() || busy;
      if (client && !isOpenAIConfigured()) {
        byId("osmInsightsStatus").textContent = missingKey;
      } else if (byId("osmInsightsStatus").textContent === missingKey) {
        byId("osmInsightsStatus").textContent = "";
      }
    }

    function renderMap(result) {
      var svg = byId("osmMap");
      svg.replaceChildren();
      svg.toggleAttribute("hidden", result.coverage === "outside");
      var list = byId("osmMapPlaces");
      list.replaceChildren();
      if (result.coverage === "outside") { return; }

      var bounds = result.bounds;
      var centerLat = (bounds.minlat + bounds.maxlat) / 2;
      var centerLon = (bounds.minlon + bounds.maxlon) / 2;
      var cosLat = Math.cos(centerLat * Math.PI / 180);
      function project(lat, lon) {
        return [(lon - centerLon) * 111195 * cosLat, (centerLat - lat) * 111195];
      }
      var corners = [
        project(bounds.minlat, bounds.minlon),
        project(bounds.maxlat, bounds.maxlon),
        project(result.client.latitude, result.client.longitude)
      ];
      var xs = corners.map(function (p) { return p[0]; });
      var ys = corners.map(function (p) { return p[1]; });
      var minX = Math.min.apply(null, xs);
      var maxX = Math.max.apply(null, xs);
      var minY = Math.min.apply(null, ys);
      var maxY = Math.max.apply(null, ys);
      var scale = Math.min(840 / Math.max(maxX - minX, 1), 340 / Math.max(maxY - minY, 1));
      var midX = (minX + maxX) / 2;
      var midY = (minY + maxY) / 2;
      function screen(lat, lon) {
        var point = project(lat, lon);
        return [450 + (point[0] - midX) * scale, 200 + (point[1] - midY) * scale];
      }
      var topLeft = screen(bounds.maxlat, bounds.minlon);
      var bottomRight = screen(bounds.minlat, bounds.maxlon);
      var defs = element("defs", {}, svg);
      var gradient = element("radialGradient", { id: "osmHeatGradient" }, defs);
      element("stop", { offset: "0%", "stop-color": "#dc322f", "stop-opacity": ".45" }, gradient);
      element("stop", { offset: "55%", "stop-color": "#f2a928", "stop-opacity": ".23" }, gradient);
      element("stop", { offset: "100%", "stop-color": "#f2a928", "stop-opacity": "0" }, gradient);
      var clip = element("clipPath", { id: "osmCoverageClip" }, defs);
      var rect = {
        x: topLeft[0], y: topLeft[1],
        width: bottomRight[0] - topLeft[0], height: bottomRight[1] - topLeft[1]
      };
      element("rect", rect, clip);
      element("rect", Object.assign({ fill: "#f4f6f1", stroke: "#9daea1", "stroke-dasharray": "5 4" }, rect), svg);
      var mapGroup = element("g", { "clip-path": "url(#osmCoverageClip)" }, svg);
      result.roads.forEach(function (road) {
        var points = road.map(function (p) { return screen(p[0], p[1]).join(","); }).join(" ");
        element("polyline", { points: points, fill: "none", stroke: "#c5cdc5", "stroke-width": "2" }, mapGroup);
      });
      result.matches.forEach(function (place) {
        var point = screen(place.latitude, place.longitude);
        element("circle", {
          cx: point[0], cy: point[1], r: 100 * scale,
          fill: "url(#osmHeatGradient)"
        }, mapGroup);
      });
      result.matches.forEach(function (place) {
        var point = screen(place.latitude, place.longitude);
        var marker = element("circle", {
          cx: point[0], cy: point[1], r: "5", fill: "#d85d38",
          stroke: "white", "stroke-width": "2"
        }, mapGroup);
        element("title", {}, marker).textContent = place.name + " (" + place.distance_m + " m)";
        var item = document.createElement("li");
        item.textContent = place.name + " — " + place.distance_m + " m";
        list.appendChild(item);
      });
      var clientPoint = screen(result.client.latitude, result.client.longitude);
      var clientMarker = element("circle", {
        cx: clientPoint[0], cy: clientPoint[1], r: "7", fill: "#4263eb",
        stroke: "white", "stroke-width": "2"
      }, svg);
      element("title", {}, clientMarker).textContent = "Client location";
    }

    async function load(nextClient) {
      client = nextClient;
      data = null;
      busy = false;
      var requestVersion = ++version;
      byId("osmMap").setAttribute("hidden", "");
      byId("osmMapPlaces").replaceChildren();
      byId("osmInsights").replaceChildren();
      byId("osmInsightsStatus").textContent = "";
      updateControls();
      if (!client) {
        byId("osmMapStatus").textContent = "Select a client to view the map.";
        return;
      }
      byId("osmMapStatus").textContent = "Loading the local OpenStreetMap extract…";
      try {
        var result = await apiRequest("/api/clients/" + client.id + "/osm-map");
        if (requestVersion !== version) { return; }
        data = result;
        if (result.coverage === "outside") {
          byId("osmMapStatus").textContent = "The search area is outside this OSM extract. Provide a larger extract to see local results.";
        } else {
          var coverage = result.coverage === "partial"
            ? "Only part of the search area is covered; results are incomplete."
            : "The search area is within the extract bounds; OSM data may still be incomplete or outdated.";
          byId("osmMapStatus").textContent = result.matches.length +
            " named category match(es) within " + result.radius_m + " m. " + coverage +
            (result.data_timestamp ? " Extract timestamp: " + result.data_timestamp + "." : " Extract timestamp unavailable.") +
            (result.omitted_named_features
              ? " " + result.omitted_named_features + " named OSM feature(s) lack supported geometry and are excluded."
              : "");
        }
        renderMap(result);
      } catch (error) {
        if (requestVersion !== version) { return; }
        byId("osmMapStatus").textContent = error.message;
      }
      updateControls();
    }

    byId("refreshOsmMapButton").addEventListener("click", function () { load(client); });
    byId("generateOsmInsightsButton").addEventListener("click", async function () {
      if (!client || !data || busy) { return; }
      var requestVersion = version;
      var days = byId("websiteAnalyticsPeriod").value;
      busy = true;
      updateControls();
      byId("osmInsights").replaceChildren();
      byId("osmInsightsStatus").textContent = "Generating map insights…";
      try {
        var result = await apiRequest(
          "/api/clients/" + client.id + "/osm-map-insights?days=" + days,
          { method: "POST" }
        );
        if (requestVersion !== version) { return; }
        if (result.source !== "openstreetmap_aggregate_and_first_party_website_analytics") {
          throw new Error("The insight source could not be verified.");
        }
        renderInsights(result, "osmInsights");
        byId("osmInsightsStatus").textContent = "Generated " +
          new Date(result.generated_at).toLocaleString() + ".";
      } catch (error) {
        if (requestVersion !== version) { return; }
        byId("osmInsightsStatus").textContent = error.message;
      } finally {
        if (requestVersion === version) {
          busy = false;
          updateControls();
        }
      }
    });

    return {
      load: load,
      updateControls: updateControls,
      periodChanged: function () {
        load(client);
      }
    };
  };
}());

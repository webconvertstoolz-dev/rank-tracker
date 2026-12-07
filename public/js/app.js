(function () {
  "use strict";

  var clients = [];
  var selectedClientId = null;
  var csrfToken = "";
  var toastTimer;
  var editingClientId = null;
  var providerStatus = {
    openai_configured: false,
    serpapi_configured: false
  };
  var latestWebsiteAnalytics = null;
  var websiteAnalyticsRequest = 0;
  var websiteInsightsRequest = 0;
  var websiteInsightsPending = false;
  var osmMap = window.createOsmMapController(apiRequest, function () {
    return providerStatus.openai_configured;
  }, renderWebsiteInsights);

  function byId(id) {
    return document.getElementById(id);
  }

  function showToast(message) {
    var toast = byId("toast");
    toast.textContent = message;
    toast.classList.add("show");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () {
      toast.classList.remove("show");
    }, 3000);
  }

  function setLoginMessage(message) {
    byId("loginMessage").textContent = message || "";
  }

  function showLogin(message) {
    csrfToken = "";
    byId("appShell").hidden = true;
    byId("loginGate").hidden = false;
    byId("logoutButton").hidden = true;
    setLoginMessage(message);
    byId("loginPassword").value = "";
  }

  function showDashboard() {
    byId("loginGate").hidden = true;
    byId("appShell").hidden = false;
    byId("logoutButton").hidden = false;
    setLoginMessage("");
  }

  async function apiRequest(path, options) {
    var requestOptions = options || {};
    var headers = Object.assign(
      { Accept: "application/json" },
      requestOptions.headers || {}
    );
    var method = (requestOptions.method || "GET").toUpperCase();

    if (requestOptions.body) {
      headers["Content-Type"] = "application/json";
    }
    if (method !== "GET" && path !== "/api/auth/login" && csrfToken) {
      headers["X-CSRF-Token"] = csrfToken;
    }

    var response = await fetch(path, Object.assign({}, requestOptions, {
      method: method,
      headers: headers,
      credentials: "same-origin"
    }));
    var result = await response.json();

    if (!response.ok) {
      var error = new Error(result.error || "The request could not be completed.");
      error.status = response.status;
      error.field = result.field;
      if (response.status === 401 && path !== "/api/auth/login") {
        showLogin("Your session expired. Sign in again to continue.");
      }
      throw error;
    }
    return result;
  }

  function formatAddress(client) {
    return [
      client.street_address,
      client.city,
      client.region,
      client.postal_code,
      client.country
    ].filter(Boolean).join(", ");
  }

  function makeInitials(name) {
    return name.split(/\s+/).filter(Boolean).slice(0, 2).map(function (part) {
      return part.charAt(0).toUpperCase();
    }).join("") || "—";
  }

  function formatRadius(meters) {
    return meters >= 1000
      ? (meters / 1000) + " km radius"
      : meters + " m radius";
  }

  function renderTrackerSetup(client) {
    var instructions = byId("websiteTrackerInstructions");
    var warning = byId("websiteTrackerWarning");
    var snippet = byId("websiteTrackerSnippet");
    warning.hidden = true;
    snippet.hidden = true;
    snippet.textContent = "";
    if (!client || !client.website) {
      instructions.textContent = "Select a client with a website to see its tracking snippet.";
      return;
    }

    var website;
    try {
      website = new URL(client.website);
    } catch (error) {
      instructions.textContent = "Update the client's website with a valid URL to set up tracking.";
      return;
    }
    if (!["http:", "https:"].includes(website.protocol) || website.origin === "null") {
      instructions.textContent = "Update the client's website with a valid HTTP or HTTPS URL to set up tracking.";
      return;
    }

    var script = document.createElement("script");
    script.async = true;
    script.src = new URL("/js/website-analytics.js", window.location.origin).href;
    script.dataset.clientId = String(client.id);
    script.dataset.websiteOrigin = website.origin;
    snippet.textContent = script.outerHTML;
    snippet.hidden = false;
    instructions.textContent =
      "Add this snippet to the client's website, visit the site, then refresh website activity. " +
      "The site must use the exact saved website origin; previous visits cannot be recovered.";

    var host = window.location.hostname.toLowerCase();
    var localHost = host === "localhost" || host.endsWith(".localhost") ||
      host === "::1" || host === "[::1]" || /^127\./.test(host);
    if (localHost || (window.location.protocol !== "https:" && website.protocol === "https:")) {
      warning.textContent =
        "This app is running on a local or non-HTTPS address. A public HTTPS website cannot reliably load this tracker; " +
        "use a publicly reachable HTTPS deployment of LocalSignal and its snippet instead.";
      warning.hidden = false;
    }
  }

  function updateIntegrationControls() {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    byId("refreshWebsiteAnalyticsButton").disabled = !client;
    byId("generateWebsiteInsightsButton").disabled = !client ||
      (!providerStatus.openai_configured && !providerStatus.serpapi_configured) ||
      websiteInsightsPending;
    osmMap.updateControls();
  }

  async function refreshProviderStatus() {
    try {
      providerStatus = await apiRequest("/api/integrations/status");
      updateIntegrationControls();
    } catch (error) {
      providerStatus = {
        openai_configured: false,
        serpapi_configured: false
      };
      updateIntegrationControls();
      showToast("Could not check insight provider setup: " + error.message);
    }
  }

  async function openProviderSettings() {
    byId("providerSettingsDialog").showModal();
    try {
      providerStatus = await apiRequest("/api/integrations/status");
      byId("openAISettingsStatus").textContent =
        providerStatus.openai_configured
          ? "OpenAI is configured on the server. The key is not displayed or sent to the browser."
          : "OpenAI is not configured. Add OPENAI_API_KEY to the server environment to enable website insights.";
      byId("serpApiSettingsStatus").textContent =
        providerStatus.serpapi_configured
          ? "SerpApi is configured on the server. The key is not displayed or sent to the browser."
          : "SerpApi is not configured. Add SERPAPI_API_KEY to the server environment and restart the app.";
      updateIntegrationControls();
    } catch (error) {
      byId("openAISettingsStatus").textContent = error.message;
      byId("serpApiSettingsStatus").textContent = error.message;
    }
  }

  function renderWebsiteAnalytics(summary) {
    if (summary && !summary.tracking_available) {
      summary = null;
    }
    var numberFormat = new Intl.NumberFormat();
    byId("websitePageViews").textContent = summary
      ? numberFormat.format(summary.page_views)
      : "—";
    byId("websitePhoneClicks").textContent = summary
      ? numberFormat.format(summary.phone_clicks)
      : "—";
    byId("websiteDirectionsClicks").textContent = summary
      ? numberFormat.format(summary.directions_clicks)
      : "—";
    byId("websiteOutboundClicks").textContent = summary
      ? numberFormat.format(summary.outbound_clicks)
      : "—";
  }

  function renderWebsiteInsights(result, containerId) {
    var container = byId(containerId || "websiteInsights");
    container.replaceChildren();
    if (!result.insights) {
      return;
    }
    var summary = document.createElement("p");
    summary.className = "website-insights-summary";
    summary.textContent = result.insights.summary;
    container.appendChild(summary);

    (result.insights.insights || []).forEach(function (insight) {
      var card = document.createElement("article");
      card.className = "website-insight";
      var title = document.createElement("h4");
      title.textContent = insight.title;
      var observation = document.createElement("p");
      observation.textContent = insight.observation;
      var evidence = document.createElement("p");
      evidence.className = "website-insight-evidence";
      evidence.textContent = "Evidence: " + insight.evidence;
      var recommendation = document.createElement("p");
      recommendation.textContent = "Next step: " + insight.recommendation;
      card.appendChild(title);
      card.appendChild(observation);
      card.appendChild(evidence);
      card.appendChild(recommendation);
      container.appendChild(card);
    });
  }

  function renderKeywordSuggestions(result) {
    var container = byId("websiteInsights");
    if (result.ai_error) {
      var error = document.createElement("p");
      error.className = "website-insights-summary";
      error.textContent = "AI suggestions unavailable: " + result.ai_error;
      container.appendChild(error);
    }
    var heading = document.createElement("h4");
    heading.className = "keyword-insights-heading";
    heading.textContent = "Keyword search positions and suggestions";
    container.appendChild(heading);
    if (["available", "partial"].indexOf(result.ranking_status) !== -1 ||
        ["available", "partial"].indexOf(result.local_ranking_status) !== -1) {
      var details = document.createElement("p");
      details.className = "website-insights-summary";
      details.textContent = "Google organic search uses the business coordinates " +
        "with an up-to-1 km mobile radius. Google Maps local listings are checked " +
        "within " + (result.local_rank_radius_m / 1000) +
        " km. Search results are snapshots and may vary.";
      container.appendChild(details);
    }
    var grid = document.createElement("div");
    grid.className = "keyword-insights-grid";
    result.keyword_suggestions.forEach(function (item) {
      var card = document.createElement("article");
      card.className = "keyword-insight";
      var keyword = document.createElement("strong");
      keyword.textContent = item.keyword;
      var rank = document.createElement("span");
      rank.className = "keyword-rank-unavailable";
      var ranking = item.ranking;
      if (ranking.status === "found") {
        rank.className = "keyword-rank-found";
        rank.textContent = "Organic position #" + ranking.position;
      } else if (ranking.status === "not_found") {
        rank.textContent = ranking.results_checked
          ? "Not found among " + ranking.results_checked + " organic results checked"
          : "No organic results returned";
      } else if (ranking.status === "not_configured") {
        rank.textContent = "Not measured: SerpApi key not configured";
      } else if (ranking.status === "website_required") {
        rank.textContent = "Not measured: add client website";
      } else {
        rank.textContent = "Search failed: " + ranking.error;
      }
      card.appendChild(keyword);
      card.appendChild(rank);
      var localRanking = item.local_ranking;
      var localRank = document.createElement("span");
      localRank.className = "keyword-rank-unavailable";
      if (localRanking.status === "found") {
        localRank.className = "keyword-rank-found";
        localRank.textContent = "Local position #" + localRanking.position +
          " within " + (localRanking.radius_m / 1000) + " km";
      } else if (localRanking.status === "not_found") {
        localRank.textContent = localRanking.results_checked
          ? "No match among " + localRanking.results_checked + " nearby listings"
          : "No nearby local listings returned";
      } else if (localRanking.status === "not_configured") {
        localRank.textContent = "Local position not measured: SerpApi key not configured";
      } else {
        localRank.textContent = "Local search failed: " + localRanking.error;
      }
      card.appendChild(localRank);
      if (ranking.checked_at) {
        var checked = document.createElement("p");
        checked.textContent = ranking.results_checked + " organic results checked · " +
          new Date(ranking.checked_at).toLocaleString();
        card.appendChild(checked);
      }
      if (localRanking.checked_at) {
        var localChecked = document.createElement("p");
        localChecked.textContent = localRanking.results_checked +
          " nearby listings checked · " +
          new Date(localRanking.checked_at).toLocaleString();
        card.appendChild(localChecked);
      }
      if (item.suggestion) {
        var suggestion = document.createElement("p");
        suggestion.textContent = item.suggestion;
        card.appendChild(suggestion);
      }
      grid.appendChild(card);
    });
    container.appendChild(grid);
    var foundOnFirstPage = result.keyword_suggestions.filter(function (item) {
      return item.ranking.status === "found";
    }).length;
    var foundLocally = result.keyword_suggestions.filter(function (item) {
      return item.local_ranking.status === "found";
    }).length;
    byId("firstPageOrganicCount").textContent = String(foundOnFirstPage);
    byId("firstPageOrganicFoot").textContent =
      foundOnFirstPage + " of " + result.keyword_suggestions.length +
      " tracked keywords found in organic results checked";
    byId("localRankingCount").textContent = String(foundLocally);
    byId("localRankingFoot").textContent =
      foundLocally + " of " + result.keyword_suggestions.length +
      " tracked keywords found in nearby listings";
  }

  function renderGeneralSuggestions(suggestions) {
    if (!suggestions.length) {
      return;
    }
    var container = byId("websiteInsights");
    var heading = document.createElement("h4");
    heading.className = "keyword-insights-heading";
    heading.textContent = "Additional ideas";
    container.appendChild(heading);
    var list = document.createElement("ul");
    list.className = "general-insights-list";
    suggestions.forEach(function (suggestion) {
      var item = document.createElement("li");
      item.textContent = suggestion;
      list.appendChild(item);
    });
    container.appendChild(list);
  }

  async function loadWebsiteAnalytics(clientId) {
    var requestId = ++websiteAnalyticsRequest;
    websiteInsightsRequest++;
    websiteInsightsPending = false;
    byId("generateWebsiteInsightsButton").textContent = "Generate insights";
    latestWebsiteAnalytics = null;
    renderWebsiteAnalytics(null);
    byId("websiteInsights").replaceChildren();
    if (!clientId) {
      byId("websiteAnalyticsStatus").textContent =
        "Select a client to view website activity.";
      updateIntegrationControls();
      return;
    }

    byId("websiteAnalyticsStatus").textContent = "Loading first-party website events…";
    try {
      var days = byId("websiteAnalyticsPeriod").value;
      var result = await apiRequest(
        "/api/clients/" + clientId + "/website-analytics?days=" + days
      );
      if (clientId !== selectedClientId || requestId !== websiteAnalyticsRequest) {
        return;
      }
      latestWebsiteAnalytics = result;
      renderWebsiteAnalytics(result);
      var eventCount = result.page_views + result.phone_clicks +
        result.directions_clicks + result.outbound_clicks;
      if (!websiteInsightsPending && !byId("websiteInsights").hasChildNodes()) {
        byId("websiteAnalyticsStatus").textContent = !result.tracking_available
          ? "Add the client's website and install the LocalSignal event tracker."
          : (eventCount
            ? "Showing " + days + " days of aggregate events. These counts are not unique visitors or completed calls."
            : "No website events have been recorded in this period yet. Check the tracker; organic keyword insights can still be generated.");
      }
    } catch (error) {
      if (clientId === selectedClientId && requestId === websiteAnalyticsRequest && !websiteInsightsPending) {
        byId("websiteAnalyticsStatus").textContent = error.message;
      }
    }
    updateIntegrationControls();
  }

  function renderSidebarClients() {
    var list = byId("sidebarClientList");
    list.replaceChildren();
    byId("sidebarClientEmpty").hidden = clients.length > 0;

    clients.forEach(function (client) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "sidebar-client" +
        (client.id === selectedClientId ? " selected" : "");
      button.dataset.clientId = String(client.id);
      button.title = client.business_name;
      if (client.id === selectedClientId) {
        button.setAttribute("aria-current", "page");
      }

      var initials = document.createElement("span");
      initials.className = "sidebar-client-initial";
      initials.textContent = makeInitials(client.business_name);
      initials.setAttribute("aria-hidden", "true");

      var name = document.createElement("span");
      name.className = "sidebar-client-name";
      name.textContent = client.business_name;

      button.appendChild(initials);
      button.appendChild(name);
      list.appendChild(button);
    });
  }

  function showClientDetails(client) {
    if (!client) {
      return;
    }
    byId("detailsBusinessName").textContent = client.business_name;
    byId("detailsClientId").textContent = client.id;
    byId("detailsCategory").textContent = client.category;
    byId("detailsContact").textContent = client.contact_name || "—";
    byId("detailsEmail").textContent = client.contact_email;
    byId("detailsPhone").textContent = client.phone || "—";
    byId("detailsWebsite").textContent = client.website || "—";
    byId("detailsAddress").textContent = formatAddress(client);
    byId("detailsLatitude").textContent = client.latitude;
    byId("detailsLongitude").textContent = client.longitude;
    byId("detailsKeywords").textContent = client.keywords.join(", ");
    byId("detailsRadius").textContent = formatRadius(client.search_radius_m);
    byId("detailsLocalRankRadius").textContent =
      formatRadius(client.local_rank_radius_m);
    byId("detailsReportFrequency").textContent =
      client.report_frequency === "off"
        ? "On demand"
        : client.report_frequency.charAt(0).toUpperCase() +
          client.report_frequency.slice(1);
    byId("clientDetailsDialog").showModal();
  }

  function openClientEditor(client) {
    var form = byId("clientForm");
    form.reset();
    editingClientId = client ? client.id : null;
    byId("clientFormMessage").textContent = "";
    byId("clientDialog").querySelector(".eyebrow").textContent =
      client ? "Edit client" : "Client setup";
    byId("clientDialogTitle").textContent =
      client ? "Edit client/business" : "Add a client/business";
    byId("saveClientButton").textContent =
      client ? "Save changes" : "Save client";
    if (client) {
      [
        "business_name",
        "category",
        "contact_name",
        "contact_email",
        "phone",
        "website",
        "latitude",
        "longitude",
        "street_address",
        "city",
        "region",
        "postal_code",
        "country",
        "search_radius_m",
        "local_rank_radius_m",
        "report_frequency"
      ].forEach(function (name) {
        form.elements.namedItem(name).value = client[name] == null
          ? ""
          : String(client[name]);
      });
      form.elements.namedItem("keywords").value = client.keywords.join("\n");
    }
    byId("clientDialog").showModal();
  }

  function updateClientDashboard() {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    var selector = byId("clientSelect");
    var logo = byId("clientLogo");
    osmMap.load(client || null);
    renderSidebarClients();
    renderTrackerSetup(client);
    byId("clientDetailsButton").disabled = !client;

    selector.replaceChildren();
    if (!client) {
      var placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = clients.length
        ? "Select a client/business"
        : "No clients yet — add your first";
      selector.appendChild(placeholder);
      byId("clientAddress").textContent = clients.length
        ? "Choose a business to view its setup."
        : "Add a business to configure organic rank tracking.";
      byId("trackingStatus").textContent = clients.length
        ? "Select a client"
        : "No clients yet";
      byId("trackingStatus").classList.add("status-pending");
      logo.textContent = "＋";
      byId("radius").disabled = true;
      byId("quickReport").disabled = true;
      byId("generateReport").disabled = true;
      byId("reportFrequency").value = "monthly";
      byId("trackedKeywordCount").textContent = "—";
      byId("summaryRadius").textContent = "—";
      byId("firstPageOrganicCount").textContent = "—";
      byId("firstPageOrganicFoot").textContent = "Generate insights to check organic positions";
      byId("localRankingCount").textContent = "—";
      byId("localRankingFoot").textContent = "Generate insights to check local positions";
      loadWebsiteAnalytics(null);
      updateIntegrationControls();
      return;
    }

    clients.forEach(function (item) {
      var option = document.createElement("option");
      option.value = String(item.id);
      option.textContent = item.business_name;
      selector.appendChild(option);
    });
    selector.value = String(client.id);
    byId("clientAddress").textContent = formatAddress(client);
    byId("trackingStatus").textContent = "Setup saved";
    byId("trackingStatus").classList.add("status-pending");
    logo.textContent = makeInitials(client.business_name);
    byId("radius").disabled = false;
    byId("radius").value = String(client.search_radius_m);
    byId("trackedKeywordCount").textContent = String(client.keywords.length);
    byId("summaryRadius").textContent = formatRadius(client.search_radius_m)
      .replace(" radius", "");
    byId("quickReport").disabled = false;
    byId("generateReport").disabled = false;
    byId("firstPageOrganicCount").textContent = "—";
    byId("firstPageOrganicFoot").textContent = "Generate insights to check organic positions";
    byId("localRankingCount").textContent = "—";
    byId("localRankingFoot").textContent = "Generate insights to check local positions";
    byId("reportFrequency").value = client.report_frequency;
    updateIntegrationControls();
    loadWebsiteAnalytics(client.id);
  }

  async function refreshClients(preferredClientId) {
    var result = await apiRequest("/api/clients");
    clients = result.clients;
    if (preferredClientId && clients.some(function (item) {
      return item.id === preferredClientId;
    })) {
      selectedClientId = preferredClientId;
    } else if (!clients.some(function (item) {
      return item.id === selectedClientId;
    })) {
      selectedClientId = clients.length ? clients[0].id : null;
    }
    updateClientDashboard();
  }

  function selectClient(clientId) {
    selectedClientId = clientId;
    updateClientDashboard();
    refreshProviderStatus();
  }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (character) {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        "\"": "&quot;",
        "'": "&#39;"
      }[character];
    });
  }

  function csvCell(value) {
    var safeValue = String(value);
    if (/^[=+\-@\t\r]/.test(safeValue)) {
      safeValue = "'" + safeValue;
    }
    return '"' + safeValue.replace(/"/g, '""') + '"';
  }

  function downloadReport(format) {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    if (!client) {
      showToast("Add or select a client before creating a report.");
      return;
    }

    var reportRows = client.keywords.map(function (keyword) {
      return [keyword];
    });
    var reportFrequency =
      byId("reportFrequency").selectedOptions[0].textContent;
    var csv = [
      ["Business", client.business_name],
      ["Category", client.category],
      ["Address", formatAddress(client)],
      ["OSM map radius", formatRadius(client.search_radius_m)],
      ["Local ranking radius", formatRadius(client.local_rank_radius_m)],
      ["Report frequency", reportFrequency],
      ["Organic ranking results", "Generated on demand and not retained in reports"],
      [],
      ["Configured keyword"]
    ].concat(reportRows).map(function (row) {
      return row.map(csvCell).join(",");
    }).join("\r\n");

    if (format === "csv") {
      var link = document.createElement("a");
      var filename = client.business_name.toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "") || "client";
      var objectUrl = URL.createObjectURL(
        new Blob([csv], { type: "text/csv;charset=utf-8" })
      );
      link.href = objectUrl;
      link.download = filename + "-local-performance.csv";
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(function () {
        URL.revokeObjectURL(objectUrl);
      }, 1000);
      showToast("The client report has been downloaded.");
      return;
    }

    var reportWindow = window.open("", "_blank");
    if (!reportWindow) {
      showToast("Allow pop-ups to open the printable report.");
      return;
    }

    var tableRows = reportRows.map(function (row) {
      return "<tr><td>" + escapeHtml(row[0]) + "</td></tr>";
    }).join("");
    var reportHtml = "<!doctype html><html><head><meta charset='utf-8'>" +
      "<title>" + escapeHtml(client.business_name) +
      " — Client report</title><style>" +
      "body{font:17px Arial,sans-serif;color:#202b40;margin:48px}" +
      "h1{font-size:31px;margin-bottom:4px}.muted{color:#718096;font-size:14px}" +
      "h2{font-size:20px;margin-top:30px}table{width:100%;border-collapse:collapse;margin-top:16px}" +
      "th,td{text-align:left;padding:11px;border-bottom:1px solid #e7ebf1}" +
      "th{color:#718096;font-size:12px;text-transform:uppercase}" +
      "@media print{body{margin:20px}}</style></head><body>" +
      "<p class='muted'>LOCALSIGNAL · CLIENT REPORT</p><h1>" +
      escapeHtml(client.business_name) + "</h1><p class='muted'>" +
      escapeHtml(formatAddress(client)) + "</p><p><strong>Category:</strong> " +
      escapeHtml(client.category) + "<br><strong>OSM map radius:</strong> " +
      escapeHtml(formatRadius(client.search_radius_m)) +
      "<br><strong>Local ranking radius:</strong> " +
      escapeHtml(formatRadius(client.local_rank_radius_m)) + "</p><p class='muted'>" +
      escapeHtml(reportFrequency) + " · Exported " +
      new Date().toLocaleDateString() +
      "</p><p>Organic ranking results are checked on demand and are not retained in this export.</p>" +
      "<h2>Configured keywords</h2>" +
      "<table><thead><tr><th>Keyword</th></tr></thead>" +
      "<tbody>" + tableRows + "</tbody></table><script>" +
      "window.onload=function(){window.print()}<\\/script></body></html>";
    reportWindow.document.write(reportHtml);
    reportWindow.document.close();
  }

  async function initialize() {
    try {
      var result = await apiRequest("/api/auth/session");
      if (!result.authenticated) {
        showLogin("");
        return;
      }
      csrfToken = result.csrf_token;
      showDashboard();
      await refreshClients();
      await refreshProviderStatus();
    } catch (error) {
      if (error.status === 401) {
        showLogin("");
      } else {
        showLogin("Could not connect to LocalSignal. Start the Python server and try again.");
      }
    }
  }

  byId("loginForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var button = byId("loginButton");
    button.disabled = true;
    setLoginMessage("");

    try {
      var result = await apiRequest("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: byId("loginUsername").value,
          password: byId("loginPassword").value
        })
      });
      csrfToken = result.csrf_token;
      showDashboard();
      await refreshClients();
      await refreshProviderStatus();
    } catch (error) {
      setLoginMessage(error.status
        ? error.message
        : "Could not connect to LocalSignal. Check the Python server.");
    } finally {
      button.disabled = false;
    }
  });

  byId("logoutButton").addEventListener("click", async function () {
    try {
      await apiRequest("/api/auth/logout", { method: "POST" });
      clients = [];
      selectedClientId = null;
      osmMap.load(null);
      loadWebsiteAnalytics(null);
      showLogin("");
    } catch (error) {
      showToast(error.message);
    }
  });

  byId("clientSelect").addEventListener("change", function (event) {
    selectClient(event.target.value ? Number(event.target.value) : null);
  });

  byId("sidebarClientList").addEventListener("click", function (event) {
    var button = event.target.closest("button[data-client-id]");
    if (button) {
      selectClient(Number(button.dataset.clientId));
    }
  });

  byId("providerSettingsButton").addEventListener("click", openProviderSettings);

  byId("closeProviderSettings").addEventListener("click", function () {
    byId("providerSettingsDialog").close();
  });

  byId("websiteAnalyticsPeriod").addEventListener("change", function () {
    loadWebsiteAnalytics(selectedClientId);
    osmMap.periodChanged();
  });

  byId("refreshWebsiteAnalyticsButton").addEventListener("click", function () {
    loadWebsiteAnalytics(selectedClientId);
  });

  byId("generateWebsiteInsightsButton").addEventListener("click", async function () {
    if (!selectedClientId || websiteInsightsPending) {
      return;
    }
    var clientId = selectedClientId;
    var days = byId("websiteAnalyticsPeriod").value;
    var requestId = ++websiteInsightsRequest;
    websiteInsightsPending = true;
    var button = byId("generateWebsiteInsightsButton");
    button.disabled = true;
    button.textContent = "Generating…";
    byId("websiteInsights").replaceChildren();
    byId("websiteAnalyticsStatus").textContent =
      "Checking configured providers and generating insights…";
    try {
      var result = await apiRequest(
        "/api/clients/" + clientId + "/website-insights?days=" + days,
        { method: "POST" }
      );
      if (clientId !== selectedClientId || requestId !== websiteInsightsRequest) {
        return;
      }
      if (result.source !==
          "first_party_website_analytics_and_user_entered_business_details") {
        throw new Error("The insight source could not be verified.");
      }
      renderWebsiteInsights(result);
      renderKeywordSuggestions(result);
      renderGeneralSuggestions(result.general_suggestions);
      var organicStatus = result.ranking_status === "available"
        ? "Organic positions checked. "
        : result.ranking_status === "partial"
          ? "Some organic searches failed; see each keyword. "
          : result.ranking_status === "error"
            ? "Organic searches failed; see each keyword. "
            : "Organic positions not measured. ";
      var localStatus = result.local_ranking_status === "available"
        ? "Nearby local positions checked."
        : result.local_ranking_status === "partial"
          ? "Some local searches failed; see each keyword."
          : result.local_ranking_status === "error"
            ? "Local searches failed; see each keyword."
            : "Nearby local positions not measured.";
      byId("websiteAnalyticsStatus").textContent =
        (result.ai_error ? "AI suggestions unavailable. " : "AI suggestions generated. ") +
        organicStatus + localStatus;
    } catch (error) {
      if (clientId === selectedClientId && requestId === websiteInsightsRequest) {
        byId("websiteAnalyticsStatus").textContent = error.message;
        showToast(error.message);
      }
    } finally {
      if (requestId === websiteInsightsRequest) {
        websiteInsightsPending = false;
        button.textContent = "Generate insights";
        updateIntegrationControls();
      }
    }
  });

  byId("clientDetailsButton").addEventListener("click", function () {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    showClientDetails(client);
  });

  function closeClientDetails() {
    byId("clientDetailsDialog").close();
  }

  byId("closeClientDetails").addEventListener("click", closeClientDetails);
  byId("closeClientDetailsButton").addEventListener("click", closeClientDetails);
  byId("editClientDetailsButton").addEventListener("click", function () {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    closeClientDetails();
    openClientEditor(client);
  });

  byId("addClientButton").addEventListener("click", function () {
    openClientEditor(null);
  });

  byId("sidebarAddClientButton").addEventListener("click", function () {
    byId("addClientButton").click();
  });

  function closeClientDialog() {
    byId("clientDialog").close();
    byId("clientForm").reset();
    byId("clientFormMessage").textContent = "";
    editingClientId = null;
    byId("clientDialog").querySelector(".eyebrow").textContent = "Client setup";
    byId("clientDialogTitle").textContent = "Add a client/business";
    byId("saveClientButton").textContent = "Save client";
  }

  byId("closeClientDialog").addEventListener("click", closeClientDialog);
  byId("cancelClientDialog").addEventListener("click", closeClientDialog);

  byId("clientForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var form = event.currentTarget;
    var message = byId("clientFormMessage");
    var saveButton = byId("saveClientButton");
    var formData = new FormData(form);
    var keywordInput = String(formData.get("keywords") || "");
    var keywords = keywordInput.split(/[\n,]+/).map(function (keyword) {
      return keyword.trim();
    }).filter(Boolean);

    var clientData = {
      business_name: formData.get("business_name"),
      category: formData.get("category"),
      contact_name: formData.get("contact_name"),
      contact_email: formData.get("contact_email"),
      phone: formData.get("phone"),
      website: formData.get("website"),
      latitude: Number(formData.get("latitude")),
      longitude: Number(formData.get("longitude")),
      street_address: formData.get("street_address"),
      city: formData.get("city"),
      region: formData.get("region"),
      postal_code: formData.get("postal_code"),
      country: formData.get("country"),
      keywords: keywords,
      search_radius_m: Number(formData.get("search_radius_m")),
      local_rank_radius_m: Number(formData.get("local_rank_radius_m")),
      report_frequency: formData.get("report_frequency")
    };
    var clientId = editingClientId;

    saveButton.disabled = true;
    message.textContent = "";
    try {
      var result = await apiRequest(
        clientId ? "/api/clients/" + clientId : "/api/clients",
        {
        method: clientId ? "PUT" : "POST",
        body: JSON.stringify(clientData)
        }
      );
      await refreshClients(result.client.id);
      await refreshProviderStatus();
      closeClientDialog();
      showToast(clientId ? "Client details updated." : "Client saved.");
    } catch (error) {
      message.textContent = error.message;
      if (error.field && form.elements.namedItem(error.field)) {
        form.elements.namedItem(error.field).focus();
      }
    } finally {
      saveButton.disabled = false;
    }
  });

  byId("radius").addEventListener("change", async function (event) {
    var client = clients.find(function (item) {
      return item.id === selectedClientId;
    });
    if (!client) {
      return;
    }

    var radius = Number(event.target.value);
    event.target.disabled = true;
    try {
      var result = await apiRequest("/api/clients/" + client.id, {
        method: "PATCH",
        body: JSON.stringify({ search_radius_m: radius })
      });
      client.search_radius_m = result.client.search_radius_m;
      if (client.id === selectedClientId) {
        osmMap.load(client);
      }
      byId("summaryRadius").textContent = formatRadius(client.search_radius_m)
        .replace(" radius", "");
      showToast("Client search radius updated.");
    } catch (error) {
      event.target.value = String(client.search_radius_m);
      showToast(error.message);
    } finally {
      event.target.disabled = false;
    }
  });

  byId("reportFormat").addEventListener("change", function (event) {
    byId("generateReport").querySelector("span").textContent =
      event.target.value === "csv" ? "Download keyword data" : "Generate report";
  });
  byId("generateReport").addEventListener("click", function () {
    downloadReport(byId("reportFormat").value);
  });
  byId("quickReport").addEventListener("click", function () {
    downloadReport("pdf");
  });
  document.querySelectorAll(".nav button").forEach(function (button) {
    button.addEventListener("click", function () {
      document.querySelectorAll(".nav button").forEach(function (item) {
        item.classList.remove("active");
      });
      button.classList.add("active");
      if (button.getAttribute("data-page") !== "Overview") {
        showToast(button.getAttribute("data-page") + " dashboard is coming soon.");
      }
    });
  });
  document.querySelectorAll("[data-toast]").forEach(function (button) {
    button.addEventListener("click", function (event) {
      event.preventDefault();
      showToast(button.getAttribute("data-toast"));
    });
  });
  initialize();
}());

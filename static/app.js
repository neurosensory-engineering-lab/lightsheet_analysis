(() => {
  const MAX_BROWSER_VOLUME_BYTES = 25 * 1024 * 1024;
  let jobId = localStorage.getItem("lightsheet-job-id") || "";
  let pollTimer = null;
  let metadataRequest = Promise.resolve();
  let sceneData = null;
  let xmlGatePassed = false;
  let sceneLoaded = false;
  const $ = (selector) => document.querySelector(selector);
  const show = (element, value = true) => element.classList.toggle("hidden", !value);
  const wizardPanels = Array.from(document.querySelectorAll("[data-wizard-step]"));
  const wizardSteps = ["Load your tracing", "Register the anatomy", "Check that tracing matches image", "Inspect the 3D atlas", "Measure selected regions"];
  let currentWizardStep = 0;
  let furthestWizardStep = 0;
  let tracingImageFilename = "";
  let qcRenderedForJob = false;
  let qcRenderRequest = null;

  function showWizardStep(index) {
    currentWizardStep = index;
    wizardPanels.forEach((panel, panelIndex) => show(panel, panelIndex === index));
    document.querySelectorAll("#wizard-stepper [data-step-target]").forEach((button) => {
      const step = Number(button.dataset.stepTarget);
      if (step === index) button.setAttribute("aria-current", "step");
      else button.removeAttribute("aria-current");
      button.disabled = step > furthestWizardStep;
    });
    const progress = $(".wizard-progress");
    progress.setAttribute("aria-valuenow", String(index + 1));
    $("#wizard-progress-bar").style.width = `${((index + 1) / wizardPanels.length) * 100}%`;
    $("#wizard-step-label").textContent = `Step ${index + 1} of ${wizardPanels.length} · ${wizardSteps[index]}`;
    window.scrollTo({ top: 0, behavior: "smooth" });
    wizardPanels[index].querySelector("h2").focus({ preventScroll: true });
  }

  function applyRegistrationDefaults(registration) {
    const voxelSizes = registration.voxel_sizes;
    if (voxelSizes?.length === 3) {
      for (const [index, axis] of ["z", "y", "x"].entries()) {
        const input = $(`#qc-form [name="d${axis}"]`);
        if (!input.value) input.value = voxelSizes[index];
      }
    }
    const origin = registration.header?.origin_xyz;
    if (origin?.length === 3) {
      for (const [index, axis] of ["x", "y", "z"].entries()) {
        const input = $(`#qc-form [name="origin_${axis}"]`);
        if (!input.value) input.value = origin[index];
      }
    }
  }

  async function continueWizard() {
    if (currentWizardStep === 0 && !jobId) {
      setStatus($("#job-status"), "Create an analysis job before continuing.", "error");
      return;
    }
    if (currentWizardStep === 1) {
      try {
        const status = await responseJson(await fetch(`/jobs/${jobId}/status`));
        applyRegistrationDefaults(status);
        if (status.status !== "complete") {
          const inProgress = ["preparing", "running", "finalizing"].includes(status.status);
          setStatus(
            $("#registration-status"),
            inProgress
              ? status.registration_phase || "Registration is still in progress."
              : "Complete registration before moving to QC.",
            inProgress ? "loading" : "error",
          );
          return;
        }
      } catch (error) {
        setStatus($("#registration-status"), error.message, "error");
        return;
      }
    }
    furthestWizardStep = Math.max(furthestWizardStep, currentWizardStep + 1);
    const nextStep = Math.min(currentWizardStep + 1, wizardPanels.length - 1);
    showWizardStep(nextStep);
    if (nextStep === 2) ensureQcRendered();
  }

  function setStatus(element, message, state = "info") {
    element.textContent = message;
    element.classList.remove("hidden", "is-loading", "error");
    if (state === "loading") element.classList.add("is-loading");
    if (state === "error") element.classList.add("error");
    element.setAttribute("role", state === "error" ? "alert" : "status");
  }

  async function withBusyButton(button, busyLabel, action) {
    if (!button || button.disabled) return;
    const idleLabel = button.textContent;
    button.disabled = true;
    button.textContent = busyLabel;
    button.classList.add("is-loading");
    button.setAttribute("aria-busy", "true");
    try {
      return await action();
    } finally {
      button.disabled = false;
      button.textContent = idleLabel;
      button.classList.remove("is-loading");
      button.removeAttribute("aria-busy");
    }
  }

  async function responseJson(response) {
    const text = await response.text();
    let body;
    if (!text && !response.ok) {
      throw new Error(`Server returned an empty response (HTTP ${response.status}).`);
    }
    try {
      body = text ? JSON.parse(text) : {};
    } catch {
      throw new Error(`Server returned HTTP ${response.status} with an invalid response.`);
    }
    if (!text) {
      throw new Error(`Server returned an empty response (HTTP ${response.status}).`);
    }
    if (!response.ok) throw new Error(body.error || `Request failed (${response.status}).`);
    return body;
  }

  async function postForm(url, form) {
    return responseJson(await fetch(url, { method: "POST", body: new FormData(form) }));
  }

  function setJob(job) {
    jobId = job.id || job.job_id;
    localStorage.setItem("lightsheet-job-id", jobId);
    tracingImageFilename = job.header?.filename || "";
    xmlGatePassed = Boolean(job.xml_on_jpx_qc?.passes);
    show($("#registration-outputs"), false);
    sceneData = null;
    sceneLoaded = false;
    qcRenderedForJob = false;
    qcRenderRequest = null;
    if (window.Plotly) {
      for (const id of ["brain-3d", "qc-xy", "qc-xz", "qc-yz", "density-plot", "diameter-plot", "tortuosity-plot", "volume-plot"]) {
        Plotly.purge(id);
      }
    }
    $("#brain-3d").replaceChildren();
    $("#region-table-body").replaceChildren();
    show($("#brain-3d"), false);
    show($("#region-selector"), false);
    show($("#qc-plots"), false);
    show($("#metric-plots"), false);
    show($("#downloads"), false);
    $("#results").replaceChildren();
    show($("#job-status"), false);
    show($("#qc-status"), false);
    $("#qc-count").textContent = "";
    for (const input of $("#qc-form").elements) {
      if (input.type === "checkbox") input.checked = false;
      else input.value = "";
    }
    show($("#quantify-status"), false);
    show($("#registration-status"), false);
    show($("#reference-warning"), false);
    show($("#qc-reference-warning"), false);
    show($("#registration-log"), false);
    $("#scene-status").textContent = "";
    show($("#scene-status"), false);
    $("#region-table-status").textContent = "";
    $("#scene-selection").textContent = "";
    const info = $("#job-info");
    const xmlImage = job.header?.filename ? ` · XML image: ${job.header.filename}` : "";
    info.textContent = `Job ${jobId} · ${job.segment_count ?? "—"} segments · ${job.node_count ?? "—"} nodes${xmlImage}`;
    show(info);
    updateReferenceWarning(referenceUpload.files[0]?.name || referencePath.value);
    furthestWizardStep = 1;
    showWizardStep(1);
  }

  function showRegistrationOutputs(registration) {
    const panel = $("#registration-outputs");
    if (!registration.registration_dir) {
      show(panel, false);
      return;
    }
    const path = document.createElement("code");
    path.textContent = registration.registration_dir;
    const location = document.createElement("p");
    location.append("Registration files are in ", path);
    const link = document.createElement("a");
    link.href = `/jobs/${jobId}/outputs`;
    link.textContent = "Open output folder: browse files and descriptions";
    link.target = "_blank";
    link.rel = "noopener";
    panel.replaceChildren(location, link);
    show(panel);
  }

  function qcSettings() {
    const form = new FormData($("#qc-form"));
    const result = {};
    for (const key of ["dx", "dy", "dz", "origin_x", "origin_y", "origin_z", "slice_z", "slice_y", "slice_x"]) {
      const value = form.get(key);
      if (value !== null && value !== "") result[key] = Number(value);
    }
    for (const key of ["axis_x", "axis_y", "axis_z"]) {
      const value = form.get(key);
      if (value) result[key] = String(value);
    }
    for (const key of ["flip_x", "flip_y", "flip_z"]) result[key] = form.has(key);
    return result;
  }

  function inspectJpx(formData) {
    const status = $("#jpx-metadata-status");
    setStatus(status, "Reading JPX voxel metadata…", "loading");
    metadataRequest = (async () => {
      try {
        const metadata = await responseJson(await fetch("/jpx-metadata", {
          method: "POST",
          body: formData,
        }));
        const spacing = metadata.voxel_sizes_zyx;
        if (spacing) {
          for (const [index, axis] of ["z", "y", "x"].entries()) {
            $(`#registration-form [name="voxel_${axis}"]`).value = spacing[index];
          }
          const factors = metadata.downsampling_factor_xyz;
          const factorMessage = factors && factors.slice(0, 2).some((factor) => Math.abs(factor - 1) > 0.01)
            ? ` X/Y pixel pitch is ${factors[0].toFixed(2)}×/${factors[1].toFixed(2)}× the declared source spacing.`
            : "";
          setStatus(
            status,
            `JPX current-grid voxel spacing: z ${spacing[0]}, y ${spacing[1]}, x ${spacing[2]} µm (${metadata.codestream_count} slices).${factorMessage}`,
          );
        } else {
          setStatus(status, `JPX has ${metadata.codestream_count} codestreams but no physical voxel spacing metadata. Enter z, y, and x spacing manually.`);
        }
      } catch (error) {
        const guidance = error.message.includes("HTTP 413")
          ? "Codespaces rejected the upload. Enter the workspace path and click Read JPX metadata; the path avoids uploading the volume."
          : "Enter the workspace path and click Read JPX metadata to avoid uploading the volume.";
        setStatus(status, `Could not read JPX metadata: ${error.message} ${guidance}`, "error");
      }
    })();
    return metadataRequest;
  }

  const referenceUpload = $("#registration-form [name='reference_file']");
  const referencePath = $("#registration-form [name='reference_path']");
  function setReferenceWarning(message) {
    if (!message) {
      show($("#reference-warning"), false);
      show($("#qc-reference-warning"), false);
      return;
    }
    const guidance =
      `${message} Different names are common when one file is a downsampled copy. ` +
      "The name alone does not mean the registration is wrong; the brain and imaged area must match. " +
      "Use the pictures to check the anatomy, and do not change scale settings just to force a visual match.";
    setStatus($("#reference-warning"), guidance, "error");
    setStatus($("#qc-reference-warning"), guidance, "error");
  }

  function updateReferenceWarning(referenceFilename) {
    const xmlName = tracingImageFilename.split(/[\\/]/).pop().toLowerCase();
    const referenceName = String(referenceFilename || "").split(/[\\/]/).pop().toLowerCase();
    if (xmlName && referenceName && xmlName !== referenceName) {
      setReferenceWarning(
        `The tracing XML names ${xmlName}, but registration uses ${referenceName}.`,
      );
    } else {
      setReferenceWarning("");
    }
  }
  function showWorkspacePathHint(file) {
    const sizeMb = (file.size / (1024 * 1024)).toFixed(1);
    setStatus(
      $("#jpx-metadata-status"),
      `This image is ${sizeMb} MB, above the 25 MiB browser-upload limit. ` +
      "The file picker cannot provide the server-side path automatically; enter the exact path to this image in the workspace field.",
      "error",
    );
    const workspaceFileName = referencePath.value.trim().split(/[\\/]/).pop().toLowerCase();
    if (workspaceFileName && workspaceFileName !== file.name.toLowerCase()) {
      referencePath.value = "";
      $("#reference-path-selected").textContent = "Enter the workspace path matching the selected file.";
    }
    referenceUpload.value = "";
    $("#reference-file-selected").textContent =
      `The selected ${file.name} was not uploaded. Enter its exact workspace path below.`;
    const workspacePathDetails = referencePath.closest("details");
    if (workspacePathDetails) workspacePathDetails.open = true;
    referenceUpload.required = !referencePath.value.trim();
    return Promise.resolve();
  }

  function inspectSelectedJpx() {
    const file = referenceUpload.files[0];
    if (file) {
      if (file.name.toLowerCase().endsWith(".jpx")) {
        if (file.size > MAX_BROWSER_VOLUME_BYTES) return showWorkspacePathHint(file);
        const formData = new FormData();
        formData.append("reference_file", file);
        return inspectJpx(formData);
      }
      setStatus($("#jpx-metadata-status"), "For TIFF images, the app starts with a 5 µm per voxel estimate. If your acquisition records list a different calibration, you can enter it in Advanced settings.");
      return Promise.resolve();
    }
    const path = referencePath.value.trim();
    if (path.toLowerCase().endsWith(".jpx")) {
      return inspectJpx(new URLSearchParams({ reference_path: path }));
    }
    setStatus($("#jpx-metadata-status"), "Choose a .jpx upload or enter its workspace path first.", "error");
    return Promise.resolve();
  }
  referenceUpload.addEventListener("change", () => {
    const selected = referenceUpload.files[0];
    const selectedText = $("#reference-file-selected");
    selectedText.textContent = selected
      ? `Selected image: ${selected.name} (${(selected.size / 1024 / 1024).toFixed(1)} MB)`
      : "No image file selected.";
    referenceUpload.required = !referenceUpload.files.length && !referencePath.value.trim();
    updateReferenceWarning(referenceUpload.files[0]?.name || referencePath.value);
    if (referenceUpload.files[0]?.name.toLowerCase().endsWith(".jpx")) inspectSelectedJpx();
    else if (referenceUpload.files[0]) inspectSelectedJpx();
  });
  referencePath.addEventListener("change", () => {
    const pathText = $("#reference-path-selected");
    pathText.textContent = referencePath.value.trim()
      ? `Workspace image: ${referencePath.value.trim()}`
      : "No workspace image path entered.";
    updateReferenceWarning(referencePath.value);
    if (referencePath.value.trim().toLowerCase().endsWith(".jpx")) inspectSelectedJpx();
    else if (referencePath.value.trim()) {
      setStatus($("#jpx-metadata-status"), "For TIFF images, the app starts with a 5 µm per voxel estimate. If your acquisition records list a different calibration, you can enter it in Advanced settings.");
    }
  });
  referencePath.addEventListener("input", () => {
    const pathText = $("#reference-path-selected");
    pathText.textContent = referencePath.value.trim()
      ? `Workspace image: ${referencePath.value.trim()}`
      : "No workspace image path entered.";
    referenceUpload.required = !referencePath.value.trim() && !referenceUpload.files.length;
    updateReferenceWarning(referencePath.value);
  });
  $("#read-jpx-metadata").addEventListener("click", (event) => {
    withBusyButton(event.currentTarget, "Reading metadata…", inspectSelectedJpx);
  });

  async function drawQc(data) {
    show($("#qc-plots"));
    const configs = [
      ["xy", "Top view", [0, 1]],
      ["xz", "Side view", [0, 2]],
      ["yz", "End view", [1, 2]],
    ];
    const plots = [];
    for (const [view, title, axes] of configs) {
      const plane = data.views[view];
      const height = axes[1] === 1 ? data.shape_zyx[1] : data.shape_zyx[0];
      const width = axes[0] === 0 ? data.shape_zyx[2] : data.shape_zyx[1];
      const points = data.points[view];
      plots.push(Plotly.newPlot(`qc-${view}`, [
        { x: [0], y: [0], mode: "markers", marker: { size: 0 }, hoverinfo: "skip", showlegend: false },
        { x: points.map((point) => point[0]), y: points.map((point) => point[1]), mode: "markers", type: "scatter", name: "XML vessel points", marker: { size: 3, color: "#00e0a4", opacity: 0.65 } },
      ], {
        title, margin: { l: 45, r: 10, t: 40, b: 35 },
        xaxis: { title: view.toUpperCase()[0], range: [0, width], scaleanchor: undefined },
        yaxis: { title: view.toUpperCase()[1], range: [height, 0], scaleanchor: "x", scaleratio: 1 },
        images: [{ source: plane.image, xref: "x", yref: "y", x: 0, y: 0, xanchor: "left", yanchor: "top", sizex: width, sizey: height, sizing: "stretch", layer: "below" }],
        showlegend: false,
      }, { responsive: true, displaylogo: false }));
    }
    await Promise.all(plots);
    $("#qc-count").textContent = `Tracing points found inside the image: ${data.in_bounds_count.toLocaleString()} of ${data.point_count.toLocaleString()}.`;
    for (const axis of ["z", "y", "x"]) {
      const input = $(`#qc-form [name="slice_${axis}"]`);
      input.max = data.shape_zyx[axis === "z" ? 0 : axis === "y" ? 1 : 2] - 1;
      if (input.value === "") input.value = data.slices[axis];
    }
  }

  async function renderQc() {
    if (!jobId) throw new Error("Create or select an analysis job first.");
    const data = await responseJson(await fetch(`/jobs/${jobId}/qc`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(qcSettings()),
    }));
    await drawQc(data);
    qcRenderedForJob = true;
    if (sceneLoaded) await renderBrainScene();
    return data;
  }

  function explainQcResult(data) {
    let coordinateDiagnostic = "";
    if (data.coordinate_extent_um_xyz?.length === 3) {
      const extent = data.coordinate_extent_um_xyz;
      const bounds = data.transformed_bounds_xyz;
      coordinateDiagnostic = bounds
        ? ` Raw tracing extent: ${extent.map((value) => value.toFixed(1)).join(" × ")} µm X/Y/Z. Transformed bounds X/Y/Z: ${bounds[0].map((value) => value.toFixed(1)).join(", ")} to ${bounds[1].map((value) => value.toFixed(1)).join(", ")} voxels.`
        : ` Raw tracing extent: ${extent.map((value) => value.toFixed(1)).join(" × ")} µm X/Y/Z.`;
    }
    if (data.in_bounds_count === 0) {
      setStatus(
        $("#qc-status"),
        "No tracing points landed inside this image. The most common cause is choosing an image from a different brain or a different crop. Go back and check the tracing's image name against the selected image; do not change advanced settings just to force an overlap." + coordinateDiagnostic,
        "error",
      );
    } else {
      const percent = Math.round(100 * data.in_bounds_count / Math.max(data.point_count, 1));
      setStatus(
        $("#qc-status"),
        `${percent}% of the tracing points fall inside the image. Look at the pictures to confirm the green dots are over the brain. If most dots are missing or outside it, check that you selected the matching image.` + coordinateDiagnostic,
      );
    }
  }

  async function ensureQcRendered() {
    if (!jobId || qcRenderedForJob) return;
    if (!qcRenderRequest) {
      qcRenderRequest = (async () => {
        setStatus($("#qc-status"), "Preparing the alignment pictures using the image and tracing information…", "loading");
        try {
          const data = await renderQc();
          explainQcResult(data);
        } catch (error) {
          setStatus($("#qc-status"), `Could not prepare the alignment pictures: ${error.message}`, "error");
        } finally {
          qcRenderRequest = null;
        }
      })();
    }
    return qcRenderRequest;
  }

  function displayXmlJpxQcResult(data) {
    xmlGatePassed = Boolean(data.passes_xml_gate);
    const metrics = $("#xml-jpx-qc-metrics");
    const ratios = data.bbox_extent_ratio_xyz.map((value) =>
      value === null ? "n/a" : value.toFixed(2)
    ).join(" / ");
    metrics.textContent =
      `Vessel points in reference volume: ${(data.points_in_volume_fraction * 100).toFixed(1)}%; ` +
      `inside tissue foreground: ${(data.points_in_foreground_fraction * 100).toFixed(1)}%; ` +
      `X/Y/Z tissue-bbox extent ratios: ${ratios}.`;
    if (data.calibration_audit) {
      const audit = data.calibration_audit;
      metrics.textContent +=
        ` XML scale X/Y/Z: ${audit.xml_scale_xy_um?.join(" / ") || "not recorded"} / ${audit.xml_zspacing_um ?? "n/a"} µm; ` +
        `supplied JPX Z/Y/X: ${audit.supplied_voxel_sizes_zyx_um.join(" / ")} µm. ` +
        `Extent-derived X/Y/Z pitches: ${audit.derived_x_pitch_from_extent_um.toFixed(3)} / ` +
        `${audit.derived_y_pitch_from_extent_um.toFixed(3)} / ${audit.derived_z_pitch_from_extent_um.toFixed(3)} µm/voxel.`;
    }
    const image = $("#xml-jpx-qc-image");
    image.src = `/jobs/${jobId}/qc-image/qc_xml_on_jpx.png?time=${Date.now()}`;
    show(image, true);
    setStatus(
      $("#xml-jpx-qc-status"),
      data.passes_xml_gate
        ? "Gate 1 passed. Brainreg is now allowed to run."
        : "Gate 1 failed: vessel points did not map inside the raw reference image. Verify the tracing source image and its transform to this reference, including any upsampling scale and origin, before Brainreg.",
      data.passes_xml_gate ? "success" : "error",
    );
    if (data.passes_xml_gate) pollStatus();
  }

  async function pollXmlJpxQc(button, attempt = 0) {
    const status = $("#xml-jpx-qc-status");
    try {
      const data = await responseJson(
        await fetch(`/jobs/${jobId}/qc/xml-on-jpx`)
      );
      if (data.status === "running") {
        setStatus(status, data.message || "Gate 1 QC is running…", "loading");
        window.setTimeout(() => pollXmlJpxQc(button), 1500);
        return;
      }
      button.disabled = false;
      if (data.status === "complete") {
        displayXmlJpxQcResult(data.result);
      } else {
        setStatus(status, data.error || "Gate 1 QC did not complete.", "error");
      }
    } catch (error) {
      if (attempt < 4) {
        setStatus(status, `Checking Gate 1 progress… ${error.message}`, "loading");
        window.setTimeout(() => pollXmlJpxQc(button, attempt + 1), 1500);
        return;
      }
      button.disabled = false;
      setStatus(status, `Could not retrieve Gate 1 status: ${error.message}`, "error");
    }
  }

  $("#run-xml-jpx-qc")?.addEventListener("click", async (event) => {
    if (!jobId) return;
    const button = event.currentTarget;
    const status = $("#xml-jpx-qc-status");
    button.disabled = true;
    setStatus(status, "Starting raw XML-on-JPX alignment QC…", "loading");
    try {
      const formData = new FormData($("#registration-form"));
      const selectedVolume = referenceUpload.files[0];
      const workspacePath = referencePath.value.trim();
      if (!selectedVolume && !workspacePath) {
        const message =
          "No reference image is being sent. Select a file no larger than 25 MiB, or enter its full workspace path.";
        setStatus(status, message, "error");
        return;
      }
      formData.set("reference_file", selectedVolume || "");
      formData.set("reference_path", workspacePath);
      formData.set("settings", JSON.stringify(qcSettings()));
      const data = await responseJson(await fetch(`/jobs/${jobId}/qc/xml-on-jpx`, {
        method: "POST",
        body: formData,
      }));
      if (data.status !== "running") {
        throw new Error("The server did not start Gate 1 QC.");
      }
      pollXmlJpxQc(button);
    } catch (error) {
      button.disabled = false;
      setStatus(status, error.message, "error");
    }
  });

  $("#run-atlas-jpx-qc")?.addEventListener("click", async (event) => {
    if (!jobId) return;
    const status = $("#atlas-jpx-qc-status");
    setStatus(status, "Generating raw atlas-on-JPX alignment pictures…", "loading");
    try {
      const data = await responseJson(await fetch(`/jobs/${jobId}/qc/atlas-on-jpx`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ atlas_qc_passed: $("#atlas-qc-confirm").checked }),
      }));
      const image = $("#atlas-jpx-qc-image");
      image.src = `/jobs/${jobId}/qc-image/qc_atlas_on_jpx.png?time=${Date.now()}`;
      show(image, true);
      setStatus(
        status,
        $("#atlas-qc-confirm").checked
          ? "Gate 2 visually confirmed."
          : "Review the three atlas views. Check the contour, midline, olfactory bulb, corpus callosum, hippocampus, and cerebellum, then confirm below.",
        $("#atlas-qc-confirm").checked ? "success" : "info",
      );
    } catch (error) {
      setStatus(status, error.message, "error");
    }
  });

  function chooseRegion(acronym) {
    if (!acronym) return;
    $("#quantify-form [name='regions']").value = acronym;
    $("#scene-selection").textContent =
      `Selected ${acronym}. Click “Quantify selected regions” to calculate its measurements.`;
  }

  function renderRegionTable(regions) {
    show($("#region-selector"));
    const query = $("#region-search").value.trim().toLowerCase();
    const filtered = regions.filter((region) =>
      region.acronym.toLowerCase().includes(query)
      || region.name.toLowerCase().includes(query)
    );
    const shown = filtered.slice(0, 100);
    const body = $("#region-table-body");
    body.replaceChildren();
    for (const region of shown) {
      const row = body.insertRow();
      for (const value of [region.acronym, region.name, region.voxel_count.toLocaleString()]) {
        const cell = row.insertCell();
        cell.textContent = value;
      }
      const cell = row.insertCell();
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Select";
      button.addEventListener("click", () => chooseRegion(region.acronym));
      cell.append(button);
    }
    $("#region-table-status").textContent = query
      ? `Showing ${shown.length} of ${filtered.length} matching regions (maximum 100). Parent structures roll up their descendant regions.`
      : `Showing ${shown.length} of ${regions.length} atlas structures. Parent structures roll up their descendant regions.`;
  }

  async function renderBrainScene() {
    if (!jobId) throw new Error("Create an analysis job first.");
    const status = $("#scene-status");
    setStatus(status, "Building the 3D atlas shell and vessel view…", "loading");
    const data = await responseJson(await fetch(`/jobs/${jobId}/scene`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(qcSettings()),
    }));
    sceneData = data;
    show($("#brain-3d"));
    const regionName = (regionId) => data.regions_by_id[String(regionId)] || {};
    const meshCustomdata = data.mesh.region_ids.map((regionId) => {
      const region = regionName(regionId);
      return [regionId, region.acronym || "unmapped", region.name || "Unmapped atlas label"];
    });
    const vesselText = data.vessels.region_ids.map((regionId) => {
      if (regionId === null) return null;
      const region = regionName(regionId);
      return region.acronym ? `${region.acronym} — ${region.name}` : "Unmapped region";
    });
    const traces = [
      {
        type: "mesh3d",
        x: data.mesh.x, y: data.mesh.y, z: data.mesh.z,
        i: data.mesh.i, j: data.mesh.j, k: data.mesh.k,
        customdata: meshCustomdata,
        color: "#a9c5d0",
        opacity: 0.25,
        flatshading: true,
        lighting: { ambient: 0.8, diffuse: 0.55, specular: 0.12, roughness: 0.85 },
        name: "Allen brain shell",
        hovertemplate: "%{customdata[1]} (%{customdata[0]})<br>%{customdata[2]}<extra>Atlas shell</extra>",
      },
      {
        type: "scatter3d",
        mode: "lines",
        x: data.vessels.x, y: data.vessels.y, z: data.vessels.z,
        customdata: data.vessels.region_ids,
        text: vesselText,
        line: { color: "rgba(201, 60, 75, 0.95)", width: 3 },
        name: "Traced vessels",
        hovertemplate: "%{text}<extra>Vessel centerline</extra>",
        connectgaps: false,
      },
    ];
    await Plotly.newPlot("brain-3d", traces, {
      margin: { l: 0, r: 0, t: 35, b: 0 },
      title: "Allen CCFv3 shell and Neurolucida vessel centerlines",
      scene: {
        aspectmode: "data",
        dragmode: "orbit",
        xaxis: { title: "X (µm)" },
        yaxis: { title: "Y (µm)" },
        zaxis: { title: "Z (µm)" },
      },
      showlegend: true,
      uirevision: "allen-brain-scene",
    }, { responsive: true, displaylogo: false });
    $("#brain-3d").on("plotly_click", (event) => {
      const picked = event.points?.[0]?.customdata;
      const regionId = Array.isArray(picked) ? picked[0] : picked;
      const region = regionName(regionId);
      if (region.acronym) chooseRegion(region.acronym);
    });
    renderRegionTable(data.regions);
    sceneLoaded = true;
    const coverageMessage =
      `The translucent surface is the registered atlas brain boundary (${data.shape_zyx.join(" × ")} atlas voxels; ` +
      `${data.physical_extent_um_xyz.map((size) => Math.round(size).toLocaleString()).join(" × ")} µm X/Y/Z). ` +
      `Surface mesh: ${data.mesh.i.length.toLocaleString()} triangles. ` +
      `Vessel points in bounds: ${data.vessels.in_bounds_point_count.toLocaleString()} / ` +
      `${data.vessels.point_count.toLocaleString()}. `;
    const message = data.vessels.in_bounds_point_count === 0
      ? `No traced vessel points overlap the registered brain. Most often the selected image is from a different brain or crop than the image named in the tracing. Go back and check the file match before changing any advanced settings. ${coverageMessage}`
      : `${coverageMessage}Click the shell or a vessel to choose a region.`;
    setStatus(status, message, data.vessels.in_bounds_point_count === 0 ? "error" : "info");
  }

  $("#load-brain-view").addEventListener("click", (event) => {
    withBusyButton(event.currentTarget, "Building 3D view…", async () => {
      try {
        await renderBrainScene();
      } catch (error) {
        setStatus($("#scene-status"), error.message, "error");
      }
    });
  });
  $("#region-search").addEventListener("input", () => {
    if (sceneData) renderRegionTable(sceneData.regions);
  });
  document.querySelectorAll("#wizard-stepper [data-step-target]").forEach((button) => {
    button.addEventListener("click", () => {
      const step = Number(button.dataset.stepTarget);
      if (step <= furthestWizardStep) {
        showWizardStep(step);
        if (step === 2) ensureQcRendered();
      }
    });
  });
  document.querySelectorAll("[data-wizard-next]").forEach((button) => {
    button.addEventListener("click", continueWizard);
  });
  document.querySelectorAll("[data-wizard-previous]").forEach((button) => {
    button.addEventListener("click", () => {
      showWizardStep(Math.max(0, currentWizardStep - 1));
    });
  });

  async function pollStatus() {
    if (!jobId) return;
    try {
      const status = await responseJson(await fetch(`/jobs/${jobId}/status`));
      const box = $("#registration-status");
      applyRegistrationDefaults(status);
      tracingImageFilename = status.header?.filename || tracingImageFilename;
      xmlGatePassed = Boolean(status.xml_on_jpx_qc?.passes);
      if (status.reference_warning) {
        setReferenceWarning(status.reference_warning);
      } else {
        updateReferenceWarning(
          referenceUpload.files[0]?.name
          || status.reference_source_name
          || referencePath.value,
        );
      }
      const log = $("#registration-log");
      log.textContent = status.log || "";
      show(log, Boolean(status.log));
      if (status.status === "preparing") {
        setStatus(
          box,
          status.registration_phase || "Preparing a memory-bounded registration volume.",
          "loading",
        );
        pollTimer = setTimeout(pollStatus, 1500);
      } else if (status.status === "running") {
        setStatus(box, "Brainreg is running. Progress updates are shown in the live log below.", "loading");
        pollTimer = setTimeout(pollStatus, 1500);
      } else if (status.status === "finalizing") {
        setStatus(box, status.registration_phase || "Copying completed outputs from temporary storage.", "loading");
        pollTimer = setTimeout(pollStatus, 1500);
      } else if (status.status === "complete") {
        setStatus(box, "Brainreg registration complete.");
        if (status.reference_warning) setStatus($("#reference-warning"), status.reference_warning, "error");
        showRegistrationOutputs(status);
      } else if (status.status === "failed") {
        const phase = status.registration_phase
          ? ` during ${status.registration_phase.replace(/[.]+$/, "").toLowerCase()}`
          : "";
        const reason = status.registration_error
          ? ` ${status.registration_error}`
          : " Review the log below for details.";
        setStatus(box, `Registration failed${phase}.${reason}`, "error");
      } else {
        setStatus(box, "Registration has not started for this job yet.");
      }
    } catch (error) {
      setStatus($("#registration-status"), error.message, "error");
    }
  }

  $("#job-form [name='tracing_file']").addEventListener("change", (event) => {
    const file = event.currentTarget.files[0];
    $("#tracing-file-selected").textContent = file
      ? `Selected tracing: ${file.name} (${(file.size / 1024 / 1024).toFixed(1)} MB)`
      : "No tracing file selected.";
  });

  $("#job-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const tracingFile = form.elements.tracing_file.files[0];
    if (tracingFile) {
      $("#tracing-file-selected").textContent =
        `Selected tracing: ${tracingFile.name} (${(tracingFile.size / 1024 / 1024).toFixed(1)} MB)`;
    }
    await withBusyButton(event.submitter, "Parsing XML…", async () => {
      setStatus($("#job-status"), "Uploading and parsing the Neurolucida XML; larger tracings may take a little while.", "loading");
      try {
        const job = await postForm("/jobs", form);
        setJob(job);
        setStatus($("#job-status"), `Analysis job ready: ${job.segment_count ?? "—"} segments and ${job.node_count ?? "—"} nodes.`);
        setStatus(
          $("#registration-status"),
          `Analysis job ready. Configure registration for the traced image ${job.header?.filename || "listed in the XML header"}.`,
        );
      } catch (error) {
        setStatus($("#job-status"), error.message, "error");
      }
    });
  });

  $("#registration-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!jobId) {
      setStatus($("#registration-status"), "Create an analysis job first.", "error");
      return;
    }
    if (!xmlGatePassed) {
      setStatus(
        $("#registration-status"),
        "Registration is blocked. Go to Step 3 and run Gate 1 (XML vessels on raw JPX). Do not start Brainreg until the raw overlay passes.",
        "error",
      );
      showWizardStep(2);
      return;
    }
    const form = event.currentTarget;
    await withBusyButton(event.submitter, "Starting registration…", async () => {
      setStatus(
        $("#registration-status"),
        "Preparing a memory-bounded registration volume from the raw reference…",
        "loading",
      );
      try {
        const selectedVolume = referenceUpload.files[0];
        if (selectedVolume && selectedVolume.size > MAX_BROWSER_VOLUME_BYTES) {
          await showWorkspacePathHint(selectedVolume);
          throw new Error("Enter the JPX workspace path before starting registration.");
        }
        if (referencePath.value.trim().toLowerCase().endsWith(".jpx")) {
          await inspectSelectedJpx();
        } else {
          await metadataRequest;
        }
        const result = await postForm(`/jobs/${jobId}/register`, form);
        if (result.reference_warning) {
          setReferenceWarning(result.reference_warning);
        } else {
          setReferenceWarning("");
        }
        if (result.status === "preparing" || result.status === "running") {
          setStatus(
            $("#registration-status"),
            result.status === "preparing"
              ? "Preparing the registration-only volume. The raw reference remains unchanged."
              : "Brainreg is running. Progress updates are shown in the live log below.",
            "loading",
          );
          clearTimeout(pollTimer);
          pollStatus();
        } else if (result.status === "complete") {
          setStatus($("#registration-status"), "Registration output selected and ready.");
          showRegistrationOutputs(result);
        }
      } catch (error) {
        setStatus($("#registration-status"), error.message, "error");
      }
    });
  });

  async function redrawQc(button) {
    await withBusyButton(button, "Updating pictures…", async () => {
      setStatus($("#qc-status"), "Updating the alignment pictures…", "loading");
      try {
        const data = await renderQc();
        explainQcResult(data);
      } catch (error) {
        setStatus($("#qc-status"), error.message, "error");
      }
    });
  }

  $("#refresh-qc").addEventListener("click", (event) => redrawQc(event.currentTarget));
  $("#qc-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await redrawQc(event.submitter);
  });

  $("#quantify-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    await withBusyButton(event.submitter, "Quantifying…", async () => {
      setStatus($("#quantify-status"), "Mapping segments and branches to atlas regions and calculating measurements…", "loading");
      try {
        if (!jobId) throw new Error("Create an analysis job first.");
        const regions = new FormData(form).get("regions").split(",").map((part) => part.trim()).filter(Boolean);
        const data = await responseJson(await fetch(`/jobs/${jobId}/quantify`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ...qcSettings(), regions }),
        }));
        const rows = data.summary;
        show($("#metric-plots"));
        const table = document.createElement("table");
        const head = table.createTHead().insertRow();
        for (const label of ["Region", "Region volume (mm³)", "Branches/mm³", "Vessel length (mm/mm³)", "Total vessel volume (mm³)", "Disconnected vessel components", "Segments", "Mean vessel diameter (µm)", "Mean tortuosity"]) {
          const cell = document.createElement("th");
          cell.textContent = label;
          head.append(cell);
        }
        const body = table.createTBody();
        for (const row of rows) {
          const cells = [
            row.region,
            row.region_volume_mm3.toPrecision(4),
            row.branch_density_per_mm3.toPrecision(4),
            row.vessel_length_density_mm_per_mm3.toPrecision(4),
            row.total_vessel_volume_mm3.toPrecision(4),
            row.unconnected_vessel_count,
            row.segment_count,
            row.mean_diameter_um == null ? "—" : row.mean_diameter_um.toFixed(2),
            row.mean_tortuosity == null ? "—" : row.mean_tortuosity.toFixed(3),
          ];
          const tr = body.insertRow();
          for (const value of cells) {
            const cell = tr.insertCell();
            cell.textContent = String(value);
          }
        }
        $("#results").replaceChildren(table);
        await Promise.all([
          Plotly.newPlot("density-plot", [{ x: rows.map((r) => r.region), y: rows.map((r) => r.branch_density_per_mm3), type: "bar", name: "Branches/mm³" }, { x: rows.map((r) => r.region), y: rows.map((r) => r.vessel_length_density_mm_per_mm3), type: "bar", name: "Vessel length (mm/mm³)", yaxis: "y2" }], { title: "Regional density", barmode: "group", yaxis: { title: "Branches/mm³" }, yaxis2: { title: "Vessel length (mm/mm³)", overlaying: "y", side: "right" } }, { responsive: true }),
          Plotly.newPlot("diameter-plot", rows.map((r) => ({ x: r.diameter_distribution_um, type: "histogram", name: r.region, opacity: .6 })), { title: "Segment diameter distribution", xaxis: { title: "Mean diameter (µm)" }, barmode: "overlay" }, { responsive: true }),
          Plotly.newPlot("tortuosity-plot", rows.map((r) => ({ x: r.tortuosity_distribution, type: "histogram", name: r.region, opacity: .6 })), { title: "Segment tortuosity", xaxis: { title: "Arc length / chord length" }, barmode: "overlay" }, { responsive: true }),
          Plotly.newPlot("volume-plot", rows.map((r) => ({ x: r.vessel_volume_distribution_um3, type: "histogram", name: r.region, opacity: .6 })), { title: "Vessel-component volume distribution", xaxis: { title: "Component volume (µm³)" }, barmode: "overlay" }, { responsive: true }),
        ]);
        for (const link of $("#downloads").querySelectorAll("[data-download]")) link.href = `/jobs/${jobId}/download/${link.dataset.download}`;
        show($("#downloads"));
        setStatus($("#quantify-status"), `Quantification complete for ${rows.length} region group${rows.length === 1 ? "" : "s"}.`);
      } catch (error) {
        setStatus($("#quantify-status"), error.message, "error");
      }
    });
  });

  if (jobId) {
    furthestWizardStep = 1;
    showWizardStep(1);
    const info = $("#job-info");
    info.textContent = `Restored job ${jobId}`;
    show(info);
    pollStatus();
  } else {
    showWizardStep(0);
  }
})();

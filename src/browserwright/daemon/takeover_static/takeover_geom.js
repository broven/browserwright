/* Pure coordinate-mapping and zoom/pan math for the takeover live view.
 * Shared between the browser (window.bwTakeoverGeom) and Node unit tests.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.bwTakeoverGeom = factory();
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const MIN_SCALE = 1.0;
  const MAX_SCALE = 5.0;
  const DOUBLE_TAP_SCALE = 2.5;

  function clamp(v, lo, hi) {
    if (!Number.isFinite(v)) return lo;
    return Math.min(hi, Math.max(lo, v));
  }

  function round2(v) {
    return Math.round(v * 100) / 100;
  }

  /**
   * Compute the rendered image content rect inside an <img>'s bounding rect,
   * accounting for `object-fit: contain` letterboxing if aspect ratios differ.
   */
  function fittedImageRect(imgRect, naturalWidth, naturalHeight) {
    if (!imgRect || imgRect.width <= 0 || imgRect.height <= 0) {
      return null;
    }
    const left = Number(imgRect.left);
    const top = Number(imgRect.top);
    const width = Number(imgRect.width);
    const height = Number(imgRect.height);
    const nw = Number(naturalWidth) || 0;
    const nh = Number(naturalHeight) || 0;

    if (nw <= 0 || nh <= 0) {
      return { left: left, top: top, width: width, height: height };
    }

    const boxRatio = width / height;
    const imgRatio = nw / nh;
    if (Math.abs(boxRatio - imgRatio) <= 0.005) {
      return { left: left, top: top, width: width, height: height };
    }

    if (imgRatio > boxRatio) {
      // Letterboxed top and bottom
      const renderedH = width / imgRatio;
      const offsetY = (height - renderedH) / 2;
      return {
        left: left,
        top: top + offsetY,
        width: width,
        height: renderedH,
      };
    }
    // Letterboxed left and right
    const renderedW = height * imgRatio;
    const offsetX = (width - renderedW) / 2;
    return {
      left: left + offsetX,
      top: top,
      width: renderedW,
      height: height,
    };
  }

  /**
   * Map a client viewport tap (clientX, clientY) on the displayed (possibly
   * CSS-zoomed/panned) frame image to remote CSS pixels.
   *
   * The JPEG's first row IS viewport y=0: Chromium's DevTools maps a canvas
   * click as `offsetY / screenZoom - screenOffsetTop`, where the image is drawn
   * at `screenOffsetTop * screenZoom` (see devtools-frontend
   * panels/screencast/InputModel.emitMouseEvent + ScreencastView). For a click
   * on the frame itself that reduces to image-relative coordinates divided
   * by the width-derived screenZoom — `metadata.offsetTop` is a *display*
   * offset in DevTools, not a remote
   * coordinate offset, and must not be added to the remote y.
   * Returns {x, y} or null if outside the rendered frame.
   */
  function mapClientPointToRemote(
    clientX,
    clientY,
    imgRect,
    metadata,
    naturalWidth,
    naturalHeight
  ) {
    const rect = fittedImageRect(imgRect, naturalWidth, naturalHeight);
    if (!rect || rect.width <= 0 || rect.height <= 0) {
      return null;
    }
    const nx = (clientX - rect.left) / rect.width;
    const ny = (clientY - rect.top) / rect.height;
    if (nx < 0 || nx > 1 || ny < 0 || ny > 1) {
      return null;
    }
    const meta = metadata || {};
    const deviceWidth = Number(meta.deviceWidth) || Number(naturalWidth) || 0;
    const deviceHeight = Number(meta.deviceHeight) || Number(naturalHeight) || 0;
    if (deviceWidth <= 0 || deviceHeight <= 0) {
      return null;
    }
    // DevTools screenZoom is rendered image width / deviceWidth. Use the
    // same DIP scale for both axes: the JPEG may omit browser top controls,
    // so its content height need not equal metadata.deviceHeight.
    const dipPerClientPixel = deviceWidth / rect.width;
    const contentHeight = rect.height * dipPerClientPixel;
    const x = clamp((clientX - rect.left) * dipPerClientPixel, 0, deviceWidth);
    const y = clamp((clientY - rect.top) * dipPerClientPixel, 0, contentHeight);
    return { x: round2(x), y: round2(y) };
  }

  /**
   * Clamp zoom scale and pan offsets (transform-origin: 0 0) within stage bounds.
   */
  function clampPan(scale, tx, ty, stageWidth, stageHeight) {
    const s = clamp(Number(scale) || 1, MIN_SCALE, MAX_SCALE);
    if (s <= 1.001 || stageWidth <= 0 || stageHeight <= 0) {
      return { scale: 1, tx: 0, ty: 0 };
    }
    const minTx = Math.min(0, stageWidth * (1 - s));
    const minTy = Math.min(0, stageHeight * (1 - s));
    return {
      scale: round2(s),
      tx: round2(clamp(Number(tx) || 0, minTx, 0)),
      ty: round2(clamp(Number(ty) || 0, minTy, 0)),
    };
  }

  /**
   * Compute new {scale, tx, ty} during a two-finger pinch gesture, keeping the
   * content point under startMid anchored to curMid.
   */
  function pinchTransform(startState, startMid, curMid, scaleRatio, stageWidth, stageHeight) {
    const baseScale = Number(startState && startState.scale) || 1;
    const baseTx = Number(startState && startState.tx) || 0;
    const baseTy = Number(startState && startState.ty) || 0;
    const newScale = clamp(baseScale * (Number(scaleRatio) || 1), MIN_SCALE, MAX_SCALE);
    if (newScale <= 1.001) {
      return { scale: 1, tx: 0, ty: 0 };
    }
    const cx = (startMid.x - baseTx) / baseScale;
    const cy = (startMid.y - baseTy) / baseScale;
    const newTx = curMid.x - cx * newScale;
    const newTy = curMid.y - cy * newScale;
    return clampPan(newScale, newTx, newTy, stageWidth, stageHeight);
  }

  /**
   * Toggle between 1x and targetScale (default 2.5x) centered on tapPoint
   * (stage-local coordinates).
   */
  function doubleTapZoom(currentState, tapPoint, stageWidth, stageHeight, targetScale) {
    const curScale = Number(currentState && currentState.scale) || 1;
    if (curScale > 1.05) {
      return { scale: 1, tx: 0, ty: 0 };
    }
    const nextScale = Number(targetScale) || DOUBLE_TAP_SCALE;
    const tx = tapPoint.x - tapPoint.x * nextScale;
    const ty = tapPoint.y - tapPoint.y * nextScale;
    return clampPan(nextScale, tx, ty, stageWidth, stageHeight);
  }

  /**
   * Whether a new tab message represents a real switch of the shown tab.
   * Compared against the previously *shown* target (not the target that last
   * produced a frame): a switch to a tab that never painted yet is still a
   * switch, and repeated tab messages for the same target are not.
   */
  function isTabSwitch(prevTargetId, nextTargetId) {
    const prev = typeof prevTargetId === "string" ? prevTargetId : "";
    const next = typeof nextTargetId === "string" ? nextTargetId : "";
    if (!next) return false;
    return Boolean(prev) && prev !== next;
  }

  return {
    MIN_SCALE: MIN_SCALE,
    MAX_SCALE: MAX_SCALE,
    DOUBLE_TAP_SCALE: DOUBLE_TAP_SCALE,
    fittedImageRect: fittedImageRect,
    mapClientPointToRemote: mapClientPointToRemote,
    clampPan: clampPan,
    pinchTransform: pinchTransform,
    doubleTapZoom: doubleTapZoom,
    isTabSwitch: isTabSwitch,
  };
});

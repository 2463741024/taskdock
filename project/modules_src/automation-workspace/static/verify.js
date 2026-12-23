"use strict";

const statusText = document.getElementById("verification-status");
let configured = false;

window.addEventListener("message", (event) => {
  if (event.source !== parent || event.data?.type !== "configure" || configured) return;
  configured = true;
  const {challenge} = event.data;
  const v3 = Boolean(challenge.challenge);
  const script = document.createElement("script");
  script.src = v3 ? "https://static.geetest.com/static/js/gt.0.4.9.js" : "https://static.geetest.com/v4/gt4.js";
  script.onerror = () => { statusText.textContent = "极验加载失败，请检查网络并重新发起登录"; };
  script.onload = () => {
    const init = v3 ? window.initGeetest : window.initGeetest4;
    const options = v3
      ? {gt: challenge.gt, challenge: challenge.challenge, offline: false, new_captcha: true,
         product: "custom", area: "#captcha", width: "250px", https: true}
      : {captchaId: challenge.gt, riskType: challenge.risk_type, product: "popup", lang: "zho",
         userInfo: JSON.stringify({session_id: challenge.session_id}), https: true, protocol: "https"};
    if (typeof init !== "function") {
      statusText.textContent = "极验初始化失败，请重新发起登录";
      return;
    }
    init(options, (captcha) => {
      const submit = () => {
        const proof = captcha.getValidate();
        if (proof) parent.postMessage({type: "proof", proof}, event.origin);
      };
      captcha.appendTo("#captcha");
      captcha.onReady(() => { statusText.textContent = "请完成下方验证"; });
      captcha.onSuccess(submit);
      if (v3) captcha.onClose(submit);
    });
  };
  document.head.append(script);
});

parent.postMessage({type: "ready"}, "*");

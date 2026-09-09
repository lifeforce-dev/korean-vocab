export default {
  rules: {
    "declaration-property-value-disallowed-list": {
      "/^(?:color|background(?:-color)?|border(?:-(?:top|right|bottom|left))?(?:-color)?|outline(?:-color)?|box-shadow|text-shadow|fill|stroke|caret-color|column-rule(?:-color)?)$/": [
        "/^(?!.*var\\()(?!inherit$|currentColor$|initial$|unset$|revert(?:-layer)?$|none$).+/",
      ],
    },
  },
};

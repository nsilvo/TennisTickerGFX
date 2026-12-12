/**
 * Builds Expo's ExpoModulesJSI pod in Swift 5 language mode.
 *
 * Its podspec asks for Swift 6, where newer Xcode compilers reject a
 * thread-safety pattern it uses (JavaScriptObject.swift: "sending 'slot'
 * risks causing data races"). In Swift 5 mode the same check is a warning.
 * Remove this plugin once an Expo release builds cleanly without it.
 */
const fs = require('fs');
const path = require('path');
const { withDangerousMod } = require('expo/config-plugins');

const MARK = '# tt-umpire: ExpoModulesJSI in Swift 5 mode';

module.exports = function withSwift5ForExpoJSI(config) {
  return withDangerousMod(config, ['ios', async cfg => {
    const podfile = path.join(cfg.modRequest.platformProjectRoot, 'Podfile');
    let src = fs.readFileSync(podfile, 'utf8');
    if (!src.includes(MARK)) {
      const hook = /post_install do \|installer\|\n/;
      if (!hook.test(src)) throw new Error('withSwift5ForExpoJSI: no post_install block in the Podfile');
      src = src.replace(hook, m => m +
        `    ${MARK}\n` +
        `    installer.pods_project.targets.each do |target|\n` +
        `      next unless target.name == 'ExpoModulesJSI'\n` +
        `      target.build_configurations.each { |c| c.build_settings['SWIFT_VERSION'] = '5.0' }\n` +
        `    end\n`);
      fs.writeFileSync(podfile, src);
    }
    return cfg;
  }]);
};

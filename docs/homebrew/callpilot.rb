# Replace both placeholders with values from the same published release.
cask "callpilot" do
  version "{{VERSION}}"
  sha256 "{{SHA256}}"

  url "https://github.com/callpilot/callpilot/releases/download/v#{version}/CallPilot-v#{version}.dmg"
  name "CallPilot"
  desc "Bluetooth voice copilot for phone calls"
  homepage "https://github.com/callpilot/callpilot"

  app "CallPilot.app"
end

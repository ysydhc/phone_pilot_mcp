Pod::Spec.new do |s|
  s.name             = 'PhonePilotProbe'
  s.version          = '0.1.0'
  s.summary          = 'Zero-dependency iOS Debug companion probe for PhonePilot Diff Coverage.'
  s.license          = { :type => 'MIT' }
  s.author           = { 'PhonePilot' => 'dev@phonepilot.local' }
  s.source           = { :path => '.' }
  s.ios.deployment_target = '12.0'
  s.source_files     = 'Sources/PhonePilotProbe/*.{h,m}'
  s.frameworks       = 'Foundation', 'UIKit'
end

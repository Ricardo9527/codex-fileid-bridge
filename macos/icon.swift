import AppKit
for size in [16,32,128,256,512] {
    for scale in [1,2] {
        let px=size*scale
        let bmp=NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:px,pixelsHigh:px,bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current=NSGraphicsContext(bitmapImageRep:bmp)
        let ct=NSGraphicsContext.current!.cgContext
        ct.scaleBy(x:CGFloat(px)/1024,y:CGFloat(px)/1024)
        let shape=NSBezierPath(roundedRect:NSRect(x:100,y:100,width:824,height:824),xRadius:198,yRadius:198)
        NSGradient(starting:NSColor(calibratedRed:0.03,green:0.25,blue:0.84,alpha:1),ending:NSColor(calibratedRed:0.08,green:0.74,blue:1,alpha:1))!.draw(in:shape,angle:75)
        NSColor.white.setStroke()
        let arch=NSBezierPath()
        arch.move(to:NSPoint(x:242,y:365))
        arch.curve(to:NSPoint(x:782,y:365),controlPoint1:NSPoint(x:385,y:655),controlPoint2:NSPoint(x:639,y:655))
        for x in [330,694] {
            arch.move(to:NSPoint(x:x,y:365));arch.line(to:NSPoint(x:x,y:622))
        }
        arch.lineWidth=65;arch.lineCapStyle = .round;arch.stroke()
        NSColor.white.setFill()
        NSBezierPath(ovalIn:NSRect(x:460,y:622,width:104,height:104)).fill()
        NSGraphicsContext.restoreGraphicsState()
        let name="build/Bridge.iconset/icon_\(size)x\(size)"+(scale==1 ? "":"@2x")+".png"
        try bmp.representation(using:.png,properties:[:])!.write(to:URL(fileURLWithPath:name))
    }
}
